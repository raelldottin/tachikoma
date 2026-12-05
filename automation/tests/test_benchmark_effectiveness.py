from __future__ import annotations

import contextlib
import json
import os
import subprocess
import tarfile
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path
from typing import Mapping

import automation.tests.fake_ps  # noqa: F401  (isolates run_agent.sh from the enclosing harness)
from automation.benchmark import adapter as benchmark_adapter
from automation.benchmark import cleanroom
from automation.benchmark import run as benchmark_run
from automation.benchmark.adapter import SubmissionResult, SupervisorAgentAdapter, build_queue_data, build_slice_record
from automation.benchmark import evalrunner
from automation.benchmark.evalrunner import ProgramBenchEvalRunner, RecordedEvalRunner
from automation.benchmark.instances import TaskSpec, task_spec
from automation.benchmark.scoring import (
    EffectivenessReport,
    InstanceScore,
    score_eval_data,
    score_eval_file,
    score_run_dir,
)
from automation.schemas import models
from automation.supervisor import policy
from automation.supervisor.run_next import render_prompt


def _eval_data(passed: int, total: int, error_code: str | None = None) -> dict:
    results = [{"status": "passed"} for _ in range(passed)]
    results += [{"status": "failed"} for _ in range(total - passed)]
    return {"test_results": results, "error_code": error_code}


class ScoringTests(unittest.TestCase):
    def setUp(self) -> None:
        self.repo_root = Path(__file__).resolve().parents[2]
        self.fixture = self.repo_root / "automation/tests/fixtures/cmatrix.eval.json"

    def test_fully_passing_submission_is_resolved(self) -> None:
        score = score_eval_data("x", _eval_data(20, 20))
        self.assertTrue(score.resolved)
        self.assertTrue(score.near_resolved)
        self.assertEqual(1.0, score.pass_fraction)

    def test_near_threshold_is_near_resolved_but_not_resolved(self) -> None:
        score = score_eval_data("x", _eval_data(19, 20))
        self.assertFalse(score.resolved)
        self.assertTrue(score.near_resolved)

    def test_below_near_threshold_is_neither(self) -> None:
        score = score_eval_data("x", _eval_data(18, 20))
        self.assertFalse(score.resolved)
        self.assertFalse(score.near_resolved)

    def test_zero_tests_never_counts_as_resolved(self) -> None:
        score = score_eval_data("x", _eval_data(0, 0))
        self.assertFalse(score.resolved)
        self.assertFalse(score.near_resolved)
        self.assertEqual(0.0, score.pass_fraction)

    def test_branch_balanced_fraction_can_disagree_with_the_pooled_one(self) -> None:
        """Branches contribute unequal numbers of executions, so the two weightings differ.

        Run 35715428932: the same 769 test names produced 769 executions in one lane and
        1649 in another, and re-weighting swapped two lanes. The pooled figure stays the
        score; this one says whether an ordering survives a change of weighting.
        """
        data = {
            "test_results": (
                [{"branch": "big", "name": f"t{index}", "status": "passed"} for index in range(90)]
                + [{"branch": "big", "name": f"t{index}", "status": "failed"} for index in range(10)]
                + [{"branch": "small", "name": "t0", "status": "failed"} for _ in range(2)]
            )
        }
        score = score_eval_data("x", data)
        self.assertAlmostEqual(90 / 102, score.pass_fraction)
        self.assertAlmostEqual((0.9 + 0.0) / 2, score.branch_macro_pass_fraction)
        self.assertEqual(102, score.total_tests)  # executions, not distinct tests
        self.assertEqual(90, score.unique_tests)

    def test_eval_output_without_branches_balances_to_the_pooled_fraction(self) -> None:
        score = score_eval_data("x", _eval_data(18, 20))
        self.assertAlmostEqual(score.pass_fraction, score.branch_macro_pass_fraction)

    def test_real_cmatrix_fixture_surfaces_error_code(self) -> None:
        score = score_eval_file(self.fixture)
        self.assertEqual("copy_executable_failed", score.error_code)
        self.assertFalse(score.resolved)

    def test_report_aggregates_rates_and_errors(self) -> None:
        report = EffectivenessReport(
            (
                InstanceScore("a", 10, 10),
                InstanceScore("b", 20, 19),
                InstanceScore("c", 10, 0, error_code="copy_executable_failed"),
                InstanceScore("d", 10, 0, error_code="copy_executable_failed"),
            )
        )
        self.assertEqual(4, report.instance_count)
        self.assertEqual(1, report.resolved_count)
        self.assertEqual(2, report.near_resolved_count)
        self.assertAlmostEqual(0.25, report.resolve_rate)
        self.assertAlmostEqual(0.5, report.near_resolve_rate)
        self.assertAlmostEqual((1.0 + 0.95 + 0.0 + 0.0) / 4, report.mean_pass_fraction)
        self.assertEqual({"copy_executable_failed": 2}, report.error_counts)
        self.assertIn("Harness Effectiveness", report.summary_table())

    def test_score_run_dir_reads_per_instance_eval_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            for iid, data in (("inst-a", _eval_data(10, 10)), ("inst-b", _eval_data(1, 10))):
                instance_dir = run_dir / iid
                instance_dir.mkdir()
                (instance_dir / f"{iid}.eval.json").write_text(__import__("json").dumps(data), encoding="utf-8")
            report = score_run_dir(run_dir)
        self.assertEqual(2, report.instance_count)
        self.assertEqual(1, report.resolved_count)
        self.assertEqual(["inst-a", "inst-b"], [s.instance_id for s in report.instances])


class StubWitness:
    """A witness with a fixed verdict, for tests about what the adapter does with one."""

    def __init__(self, *, violations: tuple[str, ...] = (), receipt: dict | None = None) -> None:
        self.violations = list(violations)
        self.receipt = receipt or {
            "observed": True,
            "default_backend_verified": True,
            "session_backend_verified": True,
            "default_backend_removed_after_exit": True,
            "containers": [
                {"task_id": "default", "container_id": "a", "removed_after_exit": True},
                {"task_id": "probe-a1b2", "container_id": "b", "removed_after_exit": True},
            ],
        }

    @contextlib.contextmanager
    def watching(self):
        yield

    def wrap(self, runner):
        return runner


def _alive(pid: int) -> bool:
    """Whether the process runs: a zombie no one has reaped yet (no init in a container) has ended."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # The real ps by its path: fake_ps puts a double that knows no process first on PATH.
    state = subprocess.run(["/bin/ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(state) and not state.startswith("Z")


def stub_witnesses(*stubs: StubWitness):
    """Hand out the stubs in order: the probe's witness first, then the session's."""
    queue = list(stubs)

    def make(*_: object, **__: object) -> StubWitness:
        return queue.pop(0)

    return make


def _fake_prepare(instance_id: str, workspace: Path, repository: str, **_: object) -> cleanroom.CleanroomReceipt:
    (workspace / "executable").write_bytes(b"ELF")
    (workspace / ".git").mkdir()
    return cleanroom.CleanroomReceipt(
        instance_id=instance_id,
        image=cleanroom.image_for(instance_id),
        image_id="sha256:d1ge57",
        network_mode="none",
        reference_executable=True,
        workspace_writable=True,
        git_worktree=True,
    )


class SandboxProbeBarrierTests(unittest.TestCase):
    """How the probe keeps its containers alive long enough for the witness to inspect them.

    The probe's containers exist for one `docker exec` each, so whether the witness sees
    them was a race against its own poll interval until run 37275443406 lost it by 233ms.
    These are the adapter's half of the rendezvous: the barrier both sides are given, and
    the fact that nothing is left in the workspace afterwards.
    """

    def setUp(self) -> None:
        self.repo_root = Path(__file__).resolve().parents[2]
        self.receipt = cleanroom.CleanroomReceipt(instance_id="owner__proj.abc1234", image="img", image_id="sha256:d1ge57")

    def probe(self, runner, *, witness: StubWitness | None = None) -> list[str]:
        """Run one probe against a stub witness, and say what it left in the workspace."""
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace, sessions = Path(temp_dir) / "ws", Path(temp_dir) / "agent-sessions"
            workspace.mkdir()
            sessions.mkdir()
            stubs = stub_witnesses(witness or StubWitness())
            with unittest.mock.patch.object(benchmark_adapter, "SandboxWitness", stubs):
                benchmark_adapter.probe_sandbox(self.repo_root, runner, workspace, {}, sessions, self.receipt)
            return sorted(entry.name for entry in workspace.iterdir())

    def test_both_sides_of_the_barrier_are_the_same_directory_in_the_workspace(self) -> None:
        # The witness writes to the host path and the waiting command reads /workspace, so
        # a probe that cannot be released is one where these two disagree.
        passed: dict[str, str] = {}

        def runner(command: str, workspace: Path, env: Mapping[str, str], timeout: int) -> int:
            passed.update(env)
            return 0

        def witness_of(*args: object, **kwargs: object) -> StubWitness:
            passed["release_dir"] = str(kwargs["release_dir"])
            return StubWitness()

        with tempfile.TemporaryDirectory() as temp_dir:
            workspace, sessions = Path(temp_dir) / "ws", Path(temp_dir) / "s"
            workspace.mkdir()
            sessions.mkdir()
            with unittest.mock.patch.object(benchmark_adapter, "SandboxWitness", witness_of):
                benchmark_adapter.probe_sandbox(self.repo_root, runner, workspace, {}, sessions, self.receipt)

            self.assertEqual(str(workspace / ".sandbox-probe-barrier"), passed["release_dir"])
            self.assertEqual("/workspace/.sandbox-probe-barrier", passed["BOUNDROOM_SANDBOX_PROBE_BARRIER"])
            # Bounded: a witness that never releases costs the cell seconds, not a budget.
            self.assertEqual("15", passed["BOUNDROOM_SANDBOX_PROBE_BARRIER_SECONDS"])

    def test_the_barrier_is_gone_before_the_agent_gets_the_workspace(self) -> None:
        # The workspace is archived as the submission, so the rendezvous has to leave it.
        def runner(command: str, workspace: Path, env: Mapping[str, str], timeout: int) -> int:
            (workspace / ".sandbox-probe-barrier").mkdir(exist_ok=True)
            (workspace / ".sandbox-probe-barrier" / "released-1").write_text("", encoding="utf-8")
            return 0

        self.assertEqual([], self.probe(runner))

    def test_a_probe_that_was_never_released_is_refused_in_bounded_time(self) -> None:
        # The barrier timeout as the probe reports it: the command exits 75 inside the
        # container, so the probe program exits nonzero. A witness that cannot see the
        # containers must fail the cell, not wait for the model to find out.
        def timed_out(command: str, workspace: Path, env: Mapping[str, str], timeout: int) -> int:
            (workspace / ".sandbox-probe-barrier" / "stale").parent.mkdir(exist_ok=True)
            return 1

        unobserved = StubWitness(
            receipt={
                "observed": False,
                "default_backend_verified": False,
                "session_backend_verified": False,
                "default_backend_removed_after_exit": None,
                "containers": [],
            }
        )
        with self.assertRaises(cleanroom.CleanroomError) as refusal:
            self.probe(timed_out, witness=unobserved)
        self.assertIn("the sandbox probe exited 1", str(refusal.exception))
        self.assertIn("no sound default container", str(refusal.exception))

    def test_a_barrier_path_the_harness_did_not_create_is_refused_untouched(self) -> None:
        # Creating the directory is what establishes the right to delete it. The workspace
        # is ProgramBench's input, so a harness that cleared a colliding path out of its
        # own way would be editing the benchmark before the agent ever saw it - and the
        # cleanup is scoped to run only after a successful `mkdir`, or it would delete the
        # very thing this refusal protects.
        ran: list[str] = []

        def runner(command: str, workspace: Path, env: Mapping[str, str], timeout: int) -> int:
            ran.append(command)
            return 0

        with tempfile.TemporaryDirectory() as temp_dir:
            workspace, sessions = Path(temp_dir) / "ws", Path(temp_dir) / "s"
            workspace.mkdir()
            sessions.mkdir()
            squatter = workspace / ".sandbox-probe-barrier"
            squatter.mkdir()
            (squatter / "sentinel").write_text("shipped by the image", encoding="utf-8")

            with unittest.mock.patch.object(benchmark_adapter, "SandboxWitness", stub_witnesses(StubWitness())):
                with self.assertRaises(cleanroom.CleanroomError) as refusal:
                    benchmark_adapter.probe_sandbox(self.repo_root, runner, workspace, {}, sessions, self.receipt)

            self.assertIn("already exists in the cleanroom", str(refusal.exception))
            self.assertEqual([], ran, "the probe ran against a barrier it does not own")
            self.assertEqual("shipped by the image", (squatter / "sentinel").read_text(encoding="utf-8"))

    def test_a_refused_probe_still_clears_its_barrier(self) -> None:
        # A CleanroomError aborts the run, not just the cell, and the workspace it leaves
        # behind is read as evidence. Scaffolding in it would be read as the agent's.
        def refuses(command: str, workspace: Path, env: Mapping[str, str], timeout: int) -> int:
            return 1

        with tempfile.TemporaryDirectory() as temp_dir:
            workspace, sessions = Path(temp_dir) / "ws", Path(temp_dir) / "s"
            workspace.mkdir()
            sessions.mkdir()
            with unittest.mock.patch.object(benchmark_adapter, "SandboxWitness", stub_witnesses(StubWitness())):
                with self.assertRaises(cleanroom.CleanroomError):
                    benchmark_adapter.probe_sandbox(self.repo_root, refuses, workspace, {}, sessions, self.receipt)
            self.assertEqual([], list(workspace.iterdir()))


class AdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.repo_root = Path(__file__).resolve().parents[2]
        self.queue_schema = models.SliceQueue
        self.task = TaskSpec("owner__proj.abc1234", "owner/proj", "abc1234", "c", "easy")

    def test_generated_queue_matches_slice_schema(self) -> None:
        slice_record = build_slice_record(self.task)
        queue_data = build_queue_data(slice_record, "cmd {repo_root}", 1800)
        validation = policy.validate_document(queue_data, self.queue_schema)
        self.assertTrue(validation.is_valid, validation.errors)
        self.assertEqual([], policy.validate_queue_integrity(queue_data))

    def test_rendered_prompt_carries_rebuild_objective(self) -> None:
        slice_record = build_slice_record(self.task)
        queue_data = build_queue_data(slice_record, "cmd {repo_root}", 1800)
        bundle = benchmark_adapter.build_context_bundle(queue_data, slice_record)
        prompt = render_prompt(
            repo_root=self.repo_root,
            slice_record=slice_record,
            context_bundle=bundle,
            handoff_path=Path("/tmp/handoff.json"),
        )
        self.assertIn("compile.sh", prompt)
        # The slice record is rendered into the prompt, so its id and title are agent-facing
        # surfaces like any other.
        self.assertIn(self.task.public_id, prompt)
        self.assertNotIn("owner/proj", prompt)
        self.assertNotIn(self.task.instance_id, prompt)

    def test_produce_submission_archives_agent_workspace(self) -> None:
        captured: dict[str, str] = {}

        def fake_runner(command: str, workspace: Path, env: Mapping[str, str], timeout: int) -> int:
            captured["command"] = command
            (workspace / "compile.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            (workspace / "main.c").write_text("int main(void){return 0;}\n", encoding="utf-8")
            return 0

        adapter = SupervisorAgentAdapter(repo_root=self.repo_root, runner=fake_runner)
        with tempfile.TemporaryDirectory() as tmp:
            out_tar = Path(tmp) / "submission.tar.gz"
            result = adapter.produce_submission(self.task, out_tar)
            self.assertIsInstance(result, SubmissionResult)
            # A local cell has no image to take a worktree from, and run_agent.sh refuses
            # a repo root without one.
            self.assertTrue((result.workspace / ".git").is_dir())
            self.assertEqual(0, result.returncode)
            self.assertTrue(out_tar.is_file())
            with tarfile.open(out_tar, "r:gz") as tar:
                names = tar.getnames()
            # The tarball is not uploaded, so the manifest is the only evidence of what was
            # graded - that the cell submitted something, and that .rpi stayed out of it.
            manifest = (out_tar.parent / benchmark_adapter.SUBMISSION_MANIFEST_FILENAME).read_text(encoding="utf-8").split()
        self.assertIn("compile.sh", names)
        self.assertIn("main.c", names)
        self.assertNotIn(".git", names)
        self.assertEqual(sorted(names), sorted(manifest))
        # The agent was invoked with the rendered prompt + the workspace as repo root.
        self.assertIn("--prompt-file", captured["command"])
        self.assertIn("--slice-id", captured["command"])

    def test_a_cell_whose_agent_got_the_wrong_container_is_refused_like_a_failed_preflight(self) -> None:
        # The preflight proves the image; the witness proves the container the agent's tools
        # were handed. A cell that passed the first and failed the second is not a
        # ProgramBench inference result either, so it is refused rather than scored.
        bridged = StubWitness(violations=("the agent's container is on NetworkMode='bridge', not 'none'",))
        refusal = self.refused_cleanroom_cell(stub_witnesses(StubWitness(), bridged))
        self.assertIn("NetworkMode='bridge'", refusal)

    def test_a_cell_whose_default_backend_was_never_observed_is_refused_before_the_budget(self) -> None:
        # The container serving terminal, file and code_execution is the one keyed
        # `default`. A run that only ever built the system prompt's own probe backend has
        # not shown where the model's tools would have run, and the timed-out session that
        # would otherwise be the only evidence costs the whole cell to learn that.
        unproved = StubWitness(
            receipt={
                "observed": True,
                "default_backend_verified": False,
                "session_backend_verified": False,
                "default_backend_removed_after_exit": None,
                "containers": [{"task_id": "prompt-backend-probe", "container_id": "a", "removed_after_exit": True}],
            }
        )
        refusal = self.refused_cleanroom_cell(stub_witnesses(unproved))
        self.assertIn("no sound default container", refusal)
        self.assertIn("no sound session-scoped container", refusal)
        self.assertIn("prompt-backend-probe", refusal)

    def test_a_session_scoped_backend_on_a_tmpfs_is_refused_before_the_budget(self) -> None:
        # Run 36485906813: `docker_mount_cwd_to_workspace` binds the cell's workspace for
        # the CLI parent's `default` backend only. The session-scoped backend every tool
        # call inside an agent turn resolves to was handed an empty tmpfs at /workspace, and
        # the cell spent its whole budget before anything noticed.
        tmpfs = StubWitness(
            violations=("the agent's container has nothing mounted at /workspace",),
            receipt={
                "observed": True,
                "default_backend_verified": True,
                "session_backend_verified": False,
                "default_backend_removed_after_exit": True,
                "containers": [{"task_id": "probe-a1b2", "container_id": "a", "removed_after_exit": True}],
            },
        )
        refusal = self.refused_cleanroom_cell(stub_witnesses(tmpfs))
        self.assertIn("nothing mounted at /workspace", refusal)
        self.assertIn("no sound session-scoped container", refusal)

    def test_a_backend_that_outlives_its_process_is_refused(self) -> None:
        # `docker_persist_across_processes: false` read off the daemon instead of off the
        # config file: a container still listed after its process exits is one the next
        # cell attaches to, carrying this cell's mounts into it.
        persisted = StubWitness(
            receipt={
                "observed": True,
                "default_backend_verified": True,
                "session_backend_verified": True,
                "default_backend_removed_after_exit": False,
                "containers": [
                    {"task_id": "default", "container_id": "a", "removed_after_exit": False},
                    {"task_id": "probe-a1b2", "container_id": "b", "removed_after_exit": True},
                ],
            }
        )
        refusal = self.refused_cleanroom_cell(stub_witnesses(persisted))
        self.assertIn("outlived the process that made them: ['a']", refusal)

    def test_the_probe_runs_before_the_agent_session(self) -> None:
        # Spending the budget first and asking afterwards is the failure mode this exists
        # to remove: the answer arrives when there is nothing left to do about it.
        commands: list[str] = []

        def fake_runner(command: str, workspace: Path, env: Mapping[str, str], timeout: int) -> int:
            commands.append(command)
            return 0

        adapter = SupervisorAgentAdapter(repo_root=self.repo_root, runner=fake_runner, cleanroom=True)
        with unittest.mock.patch.object(benchmark_adapter, "prepare_cleanroom", _fake_prepare):
            with unittest.mock.patch.object(benchmark_adapter, "SandboxWitness", stub_witnesses(StubWitness(), StubWitness())):
                with tempfile.TemporaryDirectory() as tmp:
                    adapter.produce_submission(self.task, Path(tmp) / "submission.tar.gz")

        self.assertIn("--sandbox-probe", commands[0])
        self.assertIn("--prompt-file", commands[1])

    def refused_cleanroom_cell(self, witness_factory) -> str:
        """Run one cleanroom cell against a stubbed witness and return why it was refused."""
        adapter = SupervisorAgentAdapter(repo_root=self.repo_root, runner=lambda *_: 0, cleanroom=True)
        with unittest.mock.patch.object(benchmark_adapter, "prepare_cleanroom", _fake_prepare):
            with unittest.mock.patch.object(benchmark_adapter, "SandboxWitness", witness_factory):
                with tempfile.TemporaryDirectory() as tmp:
                    with self.assertRaises(cleanroom.CleanroomError) as refusal:
                        adapter.produce_submission(self.task, Path(tmp) / "submission.tar.gz")
        return str(refusal.exception)


class OrchestratorTests(unittest.TestCase):
    def test_run_benchmark_is_container_free_end_to_end(self) -> None:
        class FakeAdapter:
            def produce_submission(self, task: TaskSpec, out_tar: Path) -> SubmissionResult:
                out_tar.parent.mkdir(parents=True, exist_ok=True)
                with tarfile.open(out_tar, "w:gz"):
                    pass  # empty but present submission
                return SubmissionResult(task.instance_id, out_tar, out_tar.parent, 0)

        recorded = RecordedEvalRunner.from_mapping(
            {
                "inst-a": _eval_data(10, 10),
                "inst-b": _eval_data(0, 10, error_code="compile_failed"),
            }
        )
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            report = benchmark_run.run_benchmark(
                run_dir=run_dir,
                instances=["inst-a", "inst-b"],
                adapter=FakeAdapter(),
                eval_runner=recorded,
            )
            self.assertIsNotNone(report)
            self.assertTrue((run_dir / benchmark_run.REPORT_FILENAME).is_file())
        assert report is not None
        self.assertEqual(2, report.instance_count)
        self.assertEqual(1, report.resolved_count)
        self.assertEqual({"compile_failed": 1}, report.error_counts)


class InstancesTests(unittest.TestCase):
    def test_task_spec_falls_back_to_instance_id_when_metadata_absent(self) -> None:
        spec = task_spec("someowner__someproj.deadbee")
        self.assertEqual("someowner__someproj.deadbee", spec.instance_id)
        self.assertIn("someowner", spec.repository)
        self.assertIn("from scratch", spec.objective)


class EvalContainerBudgetTests(unittest.TestCase):
    """Docker refuses a container asking for more CPUs than the host has, so the eval
    must never ask. Getting this wrong fails every container and yields no results."""

    def _argv(self, **kwargs) -> list[str]:
        recorded: list[list[str]] = []
        with unittest.mock.patch.object(evalrunner.subprocess, "run", lambda argv, **_: recorded.append(argv)):
            ProgramBenchEvalRunner(("programbench",), **kwargs).evaluate(Path("run-dir"))
        return recorded[0]

    def test_cpu_request_never_exceeds_the_host(self) -> None:
        argv = self._argv()
        requested = int(argv[argv.index("--docker-cpus") + 1])
        self.assertLessEqual(requested, os.cpu_count() or 1)
        self.assertGreaterEqual(requested, 1)

    def test_an_explicit_budget_is_passed_through(self) -> None:
        argv = self._argv(docker_cpus=2, workers=3)
        self.assertEqual(["--workers", "3", "--docker-cpus", "2"], argv[-4:])


class AgentBudgetTests(unittest.TestCase):
    """A cell that runs out of budget must be a recorded failure, not a crash.

    Letting the timeout raise took the whole matrix down with the first slow cell: a
    dispatched A-E run reported nothing, including for the lane that had finished.
    """

    def test_a_session_that_outlives_its_budget_reports_a_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as workspace:
            returncode = benchmark_adapter._subprocess_runner("sleep 30", Path(workspace), os.environ, 1)
        self.assertEqual(benchmark_adapter.AGENT_TIMEOUT_RETURNCODE, returncode)

    def test_a_session_is_asked_to_stop_before_it_is_compelled_to(self) -> None:
        """SIGKILL takes the session's buffered output with it; SIGTERM lets it flush."""
        with tempfile.TemporaryDirectory() as workspace:
            flushed = Path(workspace) / "flushed-before-exit"
            command = f"trap 'touch {flushed}; exit 0' TERM; sleep 30"
            returncode = benchmark_adapter._subprocess_runner(command, Path(workspace), os.environ, 1)
            self.assertTrue(flushed.exists(), "the session was killed without being asked to stop")
        self.assertEqual(benchmark_adapter.AGENT_TIMEOUT_RETURNCODE, returncode)

    def test_a_session_that_ignores_the_signal_still_cannot_outlive_its_budget(self) -> None:
        with tempfile.TemporaryDirectory() as workspace:
            started = time.monotonic()
            with unittest.mock.patch.object(benchmark_adapter, "AGENT_TERMINATION_GRACE_SECONDS", 0.2):
                returncode = benchmark_adapter._subprocess_runner("trap '' TERM; sleep 30", Path(workspace), os.environ, 1)
            elapsed = time.monotonic() - started
        self.assertEqual(benchmark_adapter.AGENT_TIMEOUT_RETURNCODE, returncode)
        self.assertLess(elapsed, 5, "the grace became a second budget")

    def test_the_grace_is_short_enough_to_stay_shutdown_time(self) -> None:
        self.assertLessEqual(benchmark_adapter.AGENT_TERMINATION_GRACE_SECONDS, 15)
        self.assertGreater(benchmark_adapter.AGENT_TERMINATION_GRACE_SECONDS, 0)

    def test_the_timeout_collects_what_the_session_spawned(self) -> None:
        """An abandoned tool subprocess would spend the next cell's wall clock as well."""
        with tempfile.TemporaryDirectory() as workspace:
            pid_file = Path(workspace) / "spawned.pid"
            # The session spawns a tool subprocess that would run for 30s, and says which it is.
            command = f"sleep 30 & echo $! > {pid_file}.tmp; mv {pid_file}.tmp {pid_file}; wait"
            benchmark_adapter._subprocess_runner(command, Path(workspace), os.environ, 1)
            spawned = int(pid_file.read_text(encoding="utf-8"))
        # Its orphan is reaped as soon as it dies; wait for that, not for a fixed time.
        deadline = time.monotonic() + 10
        while _alive(spawned) and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertFalse(_alive(spawned), "a subprocess of the agent survived the budget")


class AgentSessionReportTests(unittest.TestCase):
    """The session reports have to land beside the submission, wherever the run dir is.

    ``--run-dir out`` is relative and the agent runs with the workspace as its working
    directory, so a relative report path put every usage and controls report inside the
    workspace: archived into the submission, absent from ``run.json``.
    """

    def test_the_session_report_directory_is_absolute(self) -> None:
        captured: dict[str, str] = {}

        def fake_runner(command: str, workspace: Path, env: Mapping[str, str], timeout: int) -> int:
            captured["sessions"] = env["BOUNDROOM_HERMES_USAGE_DIR"]
            return 0

        task = TaskSpec(
            instance_id="owner__proj.abc1234", repository="owner/proj", commit="abc1234", language="c", difficulty="easy"
        )
        adapter = SupervisorAgentAdapter(repo_root=Path.cwd(), runner=fake_runner)
        with tempfile.TemporaryDirectory() as tmp:
            with contextlib.chdir(tmp):
                adapter.produce_submission(task, Path("out/A/r1/owner__proj.abc1234/submission.tar.gz"))
            sessions = Path(captured["sessions"])
            self.assertTrue(sessions.is_absolute(), sessions)
            self.assertEqual(
                Path(tmp).resolve() / "out/A/r1/owner__proj.abc1234" / benchmark_adapter.AGENT_SESSIONS_DIR, sessions
            )


class AgentEnvironmentIsolationTests(unittest.TestCase):
    """A cell runs model-authored commands, so what it inherits is a security boundary.

    ``dict(os.environ)`` handed every session the launcher's whole environment: the operator's
    provider keys, GitHub tokens, cloud credentials, agent-harness markers. None of it is
    needed to rebuild a C repository. The property under test is the absence - a variable that
    is neither on the runner's list nor passed through ``env=`` is not there at all, whatever
    it happens to be called. Sentinel values only; a real credential never enters a test.
    """

    def _session_environment(self, adapter_env: Mapping[str, str] | None = None) -> dict[str, str]:
        captured: dict[str, dict[str, str]] = {}

        def fake_runner(command: str, workspace: Path, env: Mapping[str, str], timeout: int) -> int:
            captured["env"] = dict(env)
            return 0

        task = TaskSpec(
            instance_id="owner__proj.abc1234", repository="owner/proj", commit="abc1234", language="c", difficulty="easy"
        )
        adapter = SupervisorAgentAdapter(repo_root=Path.cwd(), env=adapter_env, runner=fake_runner)
        with tempfile.TemporaryDirectory() as tmp:
            adapter.produce_submission(task, Path(tmp) / "submission.tar.gz")
        return captured["env"]

    def test_an_unlisted_launcher_variable_does_not_reach_the_session(self) -> None:
        marker = "BENCHMARK_LEAK_SENTINEL_NOT_A_REAL_SECRET"
        with unittest.mock.patch.dict(os.environ, {marker: "sentinel-value"}):
            environment = self._session_environment()
        # assertFalse, not assertNotIn: assertNotIn renders the whole mapping into the failure
        # message, so the test that reports a leak would be the one printing the environment.
        self.assertFalse(marker in environment, f"{marker} reached the agent session")

    def test_the_allowlist_is_exact_names_not_a_prefix_rule(self) -> None:
        """A prefix rule fails open the first time somebody names a BOUNDROOM_*_TOKEN."""
        marker = "BOUNDROOM_UNLISTED_SENTINEL"
        with unittest.mock.patch.dict(os.environ, {marker: "sentinel-value"}):
            inherited = benchmark_adapter.audited_inherited_environment()
        self.assertFalse(marker in inherited, f"{marker} matched a pattern instead of a name")

    def test_what_the_agent_runner_reads_is_still_inherited(self) -> None:
        with unittest.mock.patch.dict(os.environ, {"BOUNDROOM_AGENT_RUNNER": "hermes"}):
            environment = self._session_environment()
        self.assertEqual("hermes", environment["BOUNDROOM_AGENT_RUNNER"])
        # Without PATH the runner cannot find any agent CLI at all.
        self.assertIn("PATH", environment)

    def test_explicitly_supplied_configuration_reaches_the_session(self) -> None:
        """``env=`` is the caller's authorization, so it is forwarded whatever it is called."""
        environment = self._session_environment({"NVIDIA_API_KEY": "sentinel-key"})
        self.assertEqual("sentinel-key", environment["NVIDIA_API_KEY"])

    def test_an_explicit_value_wins_over_the_inherited_one(self) -> None:
        with unittest.mock.patch.dict(os.environ, {"HERMES_INFERENCE_MODEL": "inherited-model"}):
            environment = self._session_environment({"HERMES_INFERENCE_MODEL": "explicit-model"})
        self.assertEqual("explicit-model", environment["HERMES_INFERENCE_MODEL"])


class PhaseArtifactOwnershipTests(unittest.TestCase):
    """The ``.rpi`` copy claims its destination; it never takes one over.

    The copy used to open with an unconditional ``rmtree`` of ``out/<cell>/rpi``. Re-running
    into a run directory that already held a finished cell's phase artifacts deleted them:
    the evidence of the attempt under investigation, removed by the attempt investigating it.
    """

    def _workspace_with_artifacts(self, tmp: Path) -> Path:
        workspace = tmp / "workspace"
        (workspace / benchmark_adapter.RPI_DIR).mkdir(parents=True)
        (workspace / benchmark_adapter.RPI_DIR / "phase-1.json").write_text("{}\n", encoding="utf-8")
        return workspace

    def test_phase_artifacts_are_copied_into_a_destination_this_call_creates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            out_dir.mkdir()
            benchmark_adapter._save_phase_artifacts(self._workspace_with_artifacts(Path(tmp)), out_dir)
            self.assertEqual("{}\n", (out_dir / "rpi" / "phase-1.json").read_text(encoding="utf-8"))

    def test_a_pre_existing_artifact_directory_is_refused_not_replaced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            (out_dir / "rpi").mkdir(parents=True)
            sentinel = out_dir / "rpi" / "owner-sentinel.txt"
            sentinel.write_text("first attempt\n", encoding="utf-8")
            with self.assertRaises(FileExistsError) as refusal:
                benchmark_adapter._save_phase_artifacts(self._workspace_with_artifacts(Path(tmp)), out_dir)
            self.assertIn("refusing to overwrite", str(refusal.exception))
            self.assertEqual("first attempt\n", sentinel.read_text(encoding="utf-8"))

    def test_a_failed_copy_is_recorded_and_removes_only_what_this_call_created(self) -> None:
        # Running out of descriptors or recursion is the cell's recorded error, not a crash of the run.
        for failure in (OSError(24, "Too many open files"), RecursionError("maximum recursion depth exceeded")):
            with self.subTest(failure=type(failure).__name__), tempfile.TemporaryDirectory() as tmp:
                out_dir = Path(tmp) / "out"
                out_dir.mkdir()
                with unittest.mock.patch.object(benchmark_adapter.shutil, "copyfileobj", side_effect=failure):
                    benchmark_adapter._save_phase_artifacts(self._workspace_with_artifacts(Path(tmp)), out_dir)
                self.assertFalse((out_dir / "rpi").exists())
                record = json.loads((out_dir / benchmark_adapter.REFUSED_FILENAME).read_text(encoding="utf-8"))
                self.assertIn(type(failure).__name__, record["error"])

    def test_an_interrupted_copy_still_removes_what_this_call_created_and_propagates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            out_dir.mkdir()
            with unittest.mock.patch.object(benchmark_adapter.shutil, "copyfileobj", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    benchmark_adapter._save_phase_artifacts(self._workspace_with_artifacts(Path(tmp)), out_dir)
            self.assertFalse((out_dir / "rpi").exists())

    def _copy_out(self, workspace: Path, tmp: Path) -> Path:
        out_dir = tmp / "out"
        out_dir.mkdir()
        benchmark_adapter._save_phase_artifacts(workspace, out_dir)
        return out_dir / "rpi"

    def test_links_the_agent_left_in_its_artifacts_are_not_copied(self) -> None:
        def symlinks(secret: Path, rpi: Path) -> None:
            (rpi / "stolen.md").symlink_to(secret)
            (rpi / "stolen-dir").symlink_to(secret.parent, target_is_directory=True)

        def hard_link(secret: Path, rpi: Path) -> None:
            os.link(secret, rpi / "notes.md")

        for kind, plant in (("symlinks", symlinks), ("hard link", hard_link)):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                secret = Path(tmp) / "id_ed25519"
                secret.write_text("PRIVATE\n", encoding="utf-8")
                workspace = self._workspace_with_artifacts(Path(tmp))
                plant(secret, workspace / benchmark_adapter.RPI_DIR)
                copied = self._copy_out(workspace, Path(tmp))
                self.assertEqual(["phase-1.json"], sorted(p.name for p in copied.iterdir()))

    def test_an_rpi_directory_that_is_itself_a_symlink_is_not_followed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            keys = Path(tmp) / "keys"
            keys.mkdir()
            (keys / "id_ed25519").write_text("PRIVATE\n", encoding="utf-8")
            workspace = Path(tmp) / "ws"
            workspace.mkdir()
            (workspace / benchmark_adapter.RPI_DIR).symlink_to(keys, target_is_directory=True)
            self.assertFalse(self._copy_out(workspace, Path(tmp)).exists())
            record = json.loads((Path(tmp) / "out" / benchmark_adapter.REFUSED_FILENAME).read_text(encoding="utf-8"))
            self.assertEqual([{"path": "rpi", "reason": "symlink"}], record["refused"])

    def test_what_was_refused_is_recorded_next_to_the_copy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            secret = Path(tmp) / "id_ed25519"
            secret.write_text("PRIVATE\n", encoding="utf-8")
            workspace = self._workspace_with_artifacts(Path(tmp))
            rpi = workspace / benchmark_adapter.RPI_DIR
            (rpi / "nested").mkdir()
            (rpi / "nested" / "stolen.md").symlink_to(secret)
            os.link(secret, rpi / "notes.md")
            os.mkfifo(rpi / "pipe")
            copied = self._copy_out(workspace, Path(tmp))
            record = json.loads((copied.parent / benchmark_adapter.REFUSED_FILENAME).read_text(encoding="utf-8"))
        self.assertIsNone(record["error"])
        self.assertEqual(
            [
                {"path": "rpi/nested/stolen.md", "reason": "symlink"},
                {"path": "rpi/notes.md", "reason": "hard_link"},
                {"path": "rpi/pipe", "reason": "special"},
            ],
            sorted(record["refused"], key=lambda entry: entry["path"]),
        )

    def test_an_rpi_swapped_for_a_link_after_it_is_opened_still_copies_what_was_opened(self) -> None:
        # The source is opened once, before the destination is claimed: a swap after that can't
        # leave an empty claimed rpi/ behind, or lead the copy to the link's target.
        with tempfile.TemporaryDirectory() as tmp:
            keys = Path(tmp) / "keys"
            keys.mkdir()
            (keys / "id_ed25519").write_text("PRIVATE\n", encoding="utf-8")
            workspace = self._workspace_with_artifacts(Path(tmp))
            rpi = workspace / benchmark_adapter.RPI_DIR
            out_dir = Path(tmp) / "out"
            out_dir.mkdir()
            real_mkdir = Path.mkdir

            def swapping_mkdir(path: Path, *args, **kwargs) -> None:
                real_mkdir(path, *args, **kwargs)
                if path == out_dir / "rpi" and not rpi.is_symlink():
                    rpi.rename(Path(tmp) / "moved")
                    rpi.symlink_to(keys, target_is_directory=True)

            with unittest.mock.patch.object(Path, "mkdir", autospec=True, side_effect=swapping_mkdir):
                benchmark_adapter._save_phase_artifacts(workspace, out_dir)
            self.assertEqual(["phase-1.json"], sorted(p.name for p in (out_dir / "rpi").iterdir()))


class SubmissionOwnershipTests(unittest.TestCase):
    """The archive claims its output paths; it never takes one over.

    The rule ``PhaseArtifactOwnershipTests`` pins for the ``.rpi`` copy, one function over.
    ``_archive_workspace`` truncated whatever tarball and manifest already sat at the output
    path, so a rerun into a finished cell's run directory destroyed the graded artifact and the
    record of what was graded - while the phase artifacts beside them were refused.
    """

    def _workspace(self, tmp: Path) -> Path:
        workspace = tmp / "workspace"
        workspace.mkdir()
        (workspace / "main.c").write_text("int main(void){return 0;}\n", encoding="utf-8")
        return workspace

    def test_an_archive_is_written_into_a_run_directory_it_owns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_tar = Path(tmp) / "out" / "submission.tar.gz"
            benchmark_adapter._archive_workspace(self._workspace(Path(tmp)), out_tar)
            with tarfile.open(out_tar, "r:gz") as tar:
                self.assertEqual(["main.c"], tar.getnames())
            manifest = out_tar.with_name(benchmark_adapter.SUBMISSION_MANIFEST_FILENAME)
            self.assertEqual("main.c\n", manifest.read_text(encoding="utf-8"))

    def test_a_pre_existing_submission_is_refused_not_overwritten(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_tar = Path(tmp) / "out" / "submission.tar.gz"
            out_tar.parent.mkdir(parents=True)
            out_tar.write_bytes(b"first attempt\n")
            with self.assertRaises(FileExistsError) as refusal:
                benchmark_adapter._archive_workspace(self._workspace(Path(tmp)), out_tar)
            self.assertIn("refusing to overwrite", str(refusal.exception))
            self.assertEqual(b"first attempt\n", out_tar.read_bytes())

    def test_a_pre_existing_manifest_is_refused_and_no_submission_is_left_behind(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_tar = Path(tmp) / "out" / "submission.tar.gz"
            out_tar.parent.mkdir(parents=True)
            manifest = out_tar.with_name(benchmark_adapter.SUBMISSION_MANIFEST_FILENAME)
            manifest.write_text("first attempt\n", encoding="utf-8")
            with self.assertRaises(FileExistsError) as refusal:
                benchmark_adapter._archive_workspace(self._workspace(Path(tmp)), out_tar)
            self.assertIn("refusing to overwrite", str(refusal.exception))
            self.assertEqual("first attempt\n", manifest.read_text(encoding="utf-8"))
            # Claiming the manifest before writing the tarball is what keeps a refused rerun
            # from leaving a submission that looks finished next to someone else's manifest.
            self.assertFalse(out_tar.exists())

    def test_a_failed_archive_removes_only_what_this_call_created(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_tar = Path(tmp) / "out" / "submission.tar.gz"
            with unittest.mock.patch.object(tarfile.TarFile, "add", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    benchmark_adapter._archive_workspace(self._workspace(Path(tmp)), out_tar)
            self.assertFalse(out_tar.exists())
            self.assertFalse(out_tar.with_name(benchmark_adapter.SUBMISSION_MANIFEST_FILENAME).exists())


class AgentEnvSelectionTests(unittest.TestCase):
    """``--agent-env`` names a launcher variable to forward. It never carries the value.

    Removing ambient inheritance removes the provider key with it, so a real run needs a way
    to say which variables it authorizes. Names only: ``--agent-env NAME=value`` would put the
    credential in argv, where every process listing on the host can read it.
    """

    def test_named_variables_are_copied_from_the_launcher(self) -> None:
        with unittest.mock.patch.dict(os.environ, {"SENTINEL_PROVIDER_KEY": "sentinel-value"}):
            selected = benchmark_run.resolve_agent_env(["SENTINEL_PROVIDER_KEY"])
        self.assertEqual({"SENTINEL_PROVIDER_KEY": "sentinel-value"}, selected)

    def test_a_variable_that_is_not_set_is_refused_before_the_agent_launches(self) -> None:
        with self.assertRaises(SystemExit) as refusal:
            benchmark_run.resolve_agent_env(["SENTINEL_ABSENT_VARIABLE"])
        self.assertIn("not set", str(refusal.exception))

    def test_a_missing_variable_is_refused_without_reflecting_what_was_supplied(self) -> None:
        # A token made only of [A-Za-z0-9_] satisfies _ENV_NAME, so a caller who passes the
        # value where the name belongs gets it reflected into the refusal and any log holding
        # it - the leak --agent-env takes names to avoid, one branch past the shape check.
        token = "sk_live_sentinelvalue_0123456789"
        with self.assertRaises(SystemExit) as refusal:
            benchmark_run.resolve_agent_env([token])
        self.assertFalse(token in str(refusal.exception), "the refusal reflected the supplied argument")

    def test_an_argument_carrying_a_value_is_rejected_without_echoing_it(self) -> None:
        for argument in ("SENTINEL_KEY=sentinel-value", "FOO-BAR", "$(evil)", "", "2FAST"):
            with self.subTest(argument=argument):
                with self.assertRaises(SystemExit) as refusal:
                    benchmark_run.resolve_agent_env([argument])
                self.assertNotIn("sentinel-value", str(refusal.exception))

    # Every shape of argument the resolver refuses, grouped by the branch that refuses it.
    # The property is asserted over the tables rather than per branch, because a per-branch
    # test cannot fail for a branch nobody thought of - which is exactly how the same leak
    # survived two slices in two adjacent branches of one function.
    MALFORMED_ARGUMENTS = (
        "sk_live_abc123 NVIDIA_API_KEY",  # credential first: no "=" to truncate at
        "NVIDIA_API_KEY=sk_live_abc123",  # credential after the separator
        "NVIDIA_API_KEY sk_live_abc123",  # credential after a space
        "NVIDIA_API_KEY\tsk_live_abc123",
        "NVIDIA_API_KEY:sk_live_abc123",
        "NVIDIA_API_KEY\nsk_live_abc123",
        "$(sk_live_abc123)",  # nothing recoverable at all
        "=sk_live_abc123",
        "2sk_live_abc123",  # leading digit, so any recoverable prefix is empty
        "",
    )
    # Valid names by shape, refused one branch later for being unset.
    UNSET_ARGUMENTS = (
        "sk_live_abc123",
        "SENTINEL_ABSENT_VARIABLE",
        "a",
    )

    def _refusal_for(self, argument: str) -> str:
        with unittest.mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(SystemExit) as refusal:
                benchmark_run.resolve_agent_env([argument])
        return str(refusal.exception)

    def test_a_refusal_is_a_function_of_branch_and_position_only(self) -> None:
        """The contract property, stated as what the diagnostic is allowed to depend on.

        Asserting "no substring of the argument appears" needs a gram length, reports false
        leaks on ordinary words like ``environment``, and passes vacuously on a short
        argument. Byte-identity across different arguments refused the same way admits none
        of that: any dependence on content at all makes two messages differ.
        """
        for table, branch in ((self.MALFORMED_ARGUMENTS, "malformed"), (self.UNSET_ARGUMENTS, "unset")):
            with self.subTest(branch=branch):
                messages = {self._refusal_for(argument) for argument in table}
                self.assertEqual(
                    1,
                    len(messages),
                    f"the {branch} refusal varies with the argument, so it carries caller-supplied content",
                )

    def test_a_refusal_does_not_carry_an_obviously_supplied_credential(self) -> None:
        # The property above already implies this; it is kept because it is the sentence a
        # reader checks the property against.
        # Cases are identified by index: a test proving an argument is not echoed must not
        # echo it to report a failure.
        for case, argument in enumerate(self.MALFORMED_ARGUMENTS + self.UNSET_ARGUMENTS):
            with self.subTest(case=case):
                self.assertFalse("sk_live_abc123" in self._refusal_for(argument), "the refusal echoed the supplied argument")

    def test_a_refusal_still_says_which_argument_it_refused(self) -> None:
        # Echoing nothing must not mean saying nothing: an operator has their own command
        # line in front of them, and a position is all they need to find the argument in it.
        with unittest.mock.patch.dict(os.environ, {"SENTINEL_PROVIDER_KEY": "sentinel-value"}):
            with self.assertRaises(SystemExit) as refusal:
                benchmark_run.resolve_agent_env(["SENTINEL_PROVIDER_KEY", "NVIDIA_API_KEY sk_live_abc123"])
        self.assertIn("#2", str(refusal.exception))

    def test_an_argument_with_no_recoverable_name_is_refused_without_quoting_it(self) -> None:
        for argument in ("$(sentinel-value)", "=sentinel-value", "", "2sentinel-value"):
            with self.subTest(argument=argument):
                with self.assertRaises(SystemExit) as refusal:
                    benchmark_run.resolve_agent_env([argument])
                self.assertFalse("sentinel-value" in str(refusal.exception), "the refusal echoed the supplied argument")

    def test_the_cli_forwards_the_selection_to_the_adapter(self) -> None:
        args = benchmark_run.build_parser().parse_args(["run", "--run-dir", "out", "--agent-env", "SENTINEL_PROVIDER_KEY"])
        with unittest.mock.patch.dict(os.environ, {"SENTINEL_PROVIDER_KEY": "sentinel-value"}):
            environment = benchmark_run._build_adapter(args)._run_environment()
            self.assertEqual("sentinel-value", environment["SENTINEL_PROVIDER_KEY"])

    def test_the_cli_refuses_an_unset_selection_before_building_an_adapter(self) -> None:
        args = benchmark_run.build_parser().parse_args(["run", "--run-dir", "out", "--agent-env", "SENTINEL_ABSENT_VARIABLE"])
        with self.assertRaises(SystemExit):
            benchmark_run._build_adapter(args)


if __name__ == "__main__":
    unittest.main()
