"""Orchestrate and drive the ProgramBench effectiveness benchmark.

Subcommands:
  run    Produce ``submission.tar.gz`` per instance by driving the harness (no Docker).
  eval   Run ProgramBench's authoritative test suites over the submissions (Docker).
  score  Reduce eval outputs to an effectiveness report (no Docker).
  all    run -> eval -> score.
  lanes  Run the A-E effectiveness experiment (lane x repeat x instance matrix).
  compare  Reduce an existing lane matrix to lane-comparison.json/md (no Docker).

The one-phase stream-JSON diagnostic is a separate entry point on purpose - it is not a
lane and its output is not comparable with one: python -m automation.benchmark.probe.

Pick the agent and the model it talks to with the runner env, e.g. NVIDIA via Hermes:
BOUNDROOM_AGENT_RUNNER=hermes, HERMES_INFERENCE_PROVIDER=nvidia,
HERMES_INFERENCE_MODEL=moonshotai/kimi-k3, NVIDIA_API_KEY=...
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path
from typing import Optional, Sequence

from automation.supervisor import settings, telemetry, telemetry_settings

from . import judge
from .adapter import AgentAdapter, SupervisorAgentAdapter
from .evalrunner import MAX_DOCKER_CPUS, EvalRunner, ProgramBenchEvalRunner
from .instances import resolve_instances, task_spec
from .scoring import EffectivenessReport, score_run_dir, write_report
from .strategies import ALL_LANES, DELEGATION_LANES
from .tracing import benchmark_settings

REPORT_FILENAME = "effectiveness-report.json"
EX_CONFIG = 78  # sysexits.h, as run_next: required telemetry that can't be enabled
_DEFAULT_REPO_ROOT = Path(__file__).resolve().parents[2]
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


def resolve_agent_env(names: Optional[Sequence[str]]) -> dict[str, str]:
    """Copy exactly the named launcher variables through to the agent session.

    The session inherits only what the runner reads (``adapter.INHERITED_ENV_NAMES``), which
    is deliberately too little to reach a provider. This is how a run says which of its own
    variables it authorizes on top of that - a name at a time.

    Names only. ``--agent-env NAME=value`` would put credential material in argv, where every
    process listing on the host can read it. A name that is not set is refused too: a run that
    reached the provider unauthenticated would score the outage as a lane effect, and it is
    cheaper to fail now than after the first cell has spent its budget.

    **No refusal here reflects any part of what the caller supplied.** Every branch names the
    offending argument by its position and nothing else. Two earlier attempts tried to quote
    back something safe - first the part before ``=``, then the leading variable-name prefix -
    and each leaked in turn, because a credential put where a name belongs is indistinguishable
    from a name by shape alone: ``sk_live_abc123`` matches ``_ENV_NAME`` exactly, and
    ``"sk_live_abc123 NAME"`` has no ``=`` to truncate at. There is no third shape rule to
    find. The operator has their own command line in front of them; a position is enough.
    """
    selected: dict[str, str] = {}
    for position, name in enumerate(names or (), start=1):
        if not _ENV_NAME.match(name):
            raise SystemExit(
                f"--agent-env argument #{position} is not a variable name: pass the name only "
                "and set the variable in the environment."
            )
        if name not in os.environ:
            raise SystemExit(
                f"--agent-env argument #{position} names a variable that is not set in this "
                "environment; the agent was not launched."
            )
        selected[name] = os.environ[name]
    return selected


def produce_submissions(run_dir: Path, instances: Sequence[str], adapter: AgentAdapter) -> None:
    run_dir = Path(run_dir)
    for instance_id in instances:
        instance_dir = run_dir / instance_id
        instance_dir.mkdir(parents=True, exist_ok=True)
        adapter.produce_submission(task_spec(instance_id), instance_dir / "submission.tar.gz")


def score_and_write(run_dir: Path) -> EffectivenessReport:
    report = score_run_dir(run_dir)
    write_report(report, Path(run_dir) / REPORT_FILENAME)
    return report


def run_benchmark(
    run_dir: Path,
    instances: Sequence[str],
    adapter: AgentAdapter,
    eval_runner: Optional[EvalRunner] = None,
    score: bool = True,
) -> Optional[EffectivenessReport]:
    """End-to-end orchestration used by both the CLI and tests."""
    run_dir = Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    produce_submissions(run_dir, instances, adapter)
    if eval_runner is not None:
        eval_runner.evaluate(run_dir)
    if score:
        return score_and_write(run_dir)
    return None


def _build_adapter(args: argparse.Namespace) -> SupervisorAgentAdapter:
    return SupervisorAgentAdapter(
        repo_root=Path(args.repo_root),
        agent_command_template=args.agent_cmd,
        timeout_seconds=args.timeout,
        env=resolve_agent_env(args.agent_env),
        cleanroom=args.cleanroom,
    )


def _instances_from_args(args: argparse.Namespace) -> list[str]:
    explicit = list(args.instances) if args.instances else None
    return resolve_instances(explicit, use_all=args.all)


def _add_selection_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--run-dir", required=True, type=Path, help="Directory holding per-instance submissions/results.")
    parser.add_argument("--instances", nargs="*", help="Explicit instance ids (default: smoke set).")
    parser.add_argument("--all", action="store_true", help="Run the full ProgramBench instance set.")


def _add_adapter_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--repo-root", type=Path, default=_DEFAULT_REPO_ROOT, help="Harness repo root.")
    parser.add_argument("--agent-cmd", help="Override the agent command template (default: run_agent.sh).")
    parser.add_argument("--timeout", type=int, default=1800, help="Per-instance agent timeout (seconds).")
    parser.add_argument(
        "--agent-env",
        action="append",
        metavar="VARIABLE_NAME",
        default=[],
        help="Forward this launcher variable to the agent session. Repeatable. Name only, never NAME=value.",
    )
    parser.add_argument(
        "--cleanroom",
        action="store_true",
        help=(
            "Run inference inside ProgramBench's own cleanroom image: the reference ./executable and "
            "its bundled documentation in the workspace, model-facing tools air-gapped. Needs Docker "
            "and an x86_64 host, and refuses to run if the environment fails its preflight."
        ),
    )


def _add_eval_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--workers", type=int, help="ProgramBench eval workers.")
    parser.add_argument(
        "--docker-cpus",
        type=int,
        help=f"CPUs per eval container (default: host CPUs, capped at {MAX_DOCKER_CPUS}).",
    )
    parser.add_argument(
        "--programbench-cmd",
        nargs="+",
        default=["uvx", "programbench"],
        help="Command used to invoke the ProgramBench CLI.",
    )


def _add_lane_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--lanes",
        nargs="+",
        default=list(ALL_LANES),
        help=(
            f"Lanes to run (default: {' '.join(ALL_LANES)}). {' and '.join(DELEGATION_LANES)} run only when named: "
            "a planning session's lane plan, its children in parallel (F) or one after another (G)."
        ),
    )
    parser.add_argument("--repeats", type=int, default=1, help="Attempts per lane/instance. Use >=2; one run is noisy.")


def _add_judge_args(parser: argparse.ArgumentParser) -> None:
    group = parser.add_argument_group("stop gate", "Stop repeating once every lane's code is good enough.")
    group.add_argument(
        "--judge",
        action="store_true",
        help=(
            "Make --repeats a ceiling: after each round, stop when every cell passes ProgramBench's tests "
            "and an LLM judge, run through the lanes' own agent command. Needs --eval."
        ),
    )
    group.add_argument(
        "--min-repeats",
        type=int,
        default=judge.DEFAULT_MIN_REPEATS,
        help=f"Rounds to run before the gate may stop (default: {judge.DEFAULT_MIN_REPEATS}).",
    )
    group.add_argument(
        "--judge-pass-fraction",
        type=float,
        default=judge.DEFAULT_PASS_FRACTION,
        help=f"Test pass fraction a cell needs before it is judged (default: {judge.DEFAULT_PASS_FRACTION}).",
    )
    group.add_argument(
        "--judge-min-score",
        type=int,
        default=judge.DEFAULT_MIN_SCORE,
        help=f"Judge score, 0-10, a cell needs (default: {judge.DEFAULT_MIN_SCORE}).",
    )
    group.add_argument("--judge-agent-cmd", help="Judge command template (default: the lanes' --agent-cmd).")
    group.add_argument(
        "--judge-timeout",
        type=int,
        default=judge.DEFAULT_JUDGE_TIMEOUT_SECONDS,
        help=f"Seconds per judge session (default: {judge.DEFAULT_JUDGE_TIMEOUT_SECONDS}).",
    )


def lanes_usage_error(args: argparse.Namespace) -> Optional[str]:
    """The first reason ``lanes`` can't run with these arguments, or None."""
    if args.judge and args.cleanroom:
        return (
            "--judge can't be used with --cleanroom yet: the lanes' tools run in ProgramBench's image, "
            "but the judge's would run on this machine while it reads model-written code"
        )
    if args.judge and not args.eval:
        return "--judge needs --eval: the gate reads ProgramBench's tests before it pays for a judge"
    if args.judge and not 1 <= args.min_repeats <= args.repeats:
        return f"--min-repeats must be between 1 and --repeats ({args.repeats}), got {args.min_repeats}"
    return None


def build_stop_gate(args: argparse.Namespace, env: dict[str, str]) -> Optional[judge.StopGate]:
    """The stop gate ``lanes --judge`` asked for, judged by the lanes' own agent, or None.

    ``env`` is the lanes' resolved agent environment, so the judge is handed the same one.
    """
    if not args.judge:
        return None
    return judge.StopGate(
        judge=judge.Judge(
            repo_root=Path(args.repo_root),
            command_template=args.judge_agent_cmd or args.agent_cmd,
            env=env,
            timeout_seconds=args.judge_timeout,
        ),
        min_repeats=args.min_repeats,
        pass_fraction=args.judge_pass_fraction,
        min_score=args.judge_min_score,
    )


def experiment_telemetry(args: argparse.Namespace) -> Optional[telemetry.Telemetry]:
    """The experiment's one telemetry handle, or None after saying why it can't start."""
    settings = benchmark_settings(vars(args), os.environ)
    for message in settings.messages:
        print(message, file=sys.stderr)
    if settings.refusal:
        print(f"stop: {settings.refusal}", file=sys.stderr)
        return None
    repo_root = Path(args.repo_root)
    try:
        tracer = telemetry.configure(
            settings, repo_root=repo_root, run_id=telemetry.new_run_id(), service_version=telemetry.version(repo_root)
        )
    except telemetry.TelemetryRefused as error:
        print(f"stop: {error}", file=sys.stderr)
        return None
    for message in tracer.messages:
        print(message, file=sys.stderr)
    return tracer


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m automation.benchmark", description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    run_parser = subparsers.add_parser("run", help="Produce submissions (no Docker).")
    _add_selection_args(run_parser)
    _add_adapter_args(run_parser)

    eval_parser = subparsers.add_parser("eval", help="Run ProgramBench eval (Docker).")
    eval_parser.add_argument("--run-dir", required=True, type=Path)
    _add_eval_args(eval_parser)

    score_parser = subparsers.add_parser("score", help="Score eval outputs (no Docker).")
    score_parser.add_argument("--run-dir", required=True, type=Path)

    all_parser = subparsers.add_parser("all", help="run -> eval -> score.")
    _add_selection_args(all_parser)
    _add_adapter_args(all_parser)
    _add_eval_args(all_parser)

    lanes_parser = subparsers.add_parser("lanes", help="Run the A-E effectiveness experiment.")
    _add_selection_args(lanes_parser)
    _add_adapter_args(lanes_parser)
    _add_lane_args(lanes_parser)
    _add_eval_args(lanes_parser)
    lanes_parser.add_argument("--eval", action="store_true", help="Also run ProgramBench eval (Docker) per cell.")
    _add_judge_args(lanes_parser)
    # The flags run_next takes, read from this command line only: a benchmark is traced only
    # when this run asks for it, never because a live run's settings are in the environment.
    telemetry_settings.add_flags(lanes_parser)

    compare_parser = subparsers.add_parser("compare", help="Compare an existing lane matrix (no Docker).")
    compare_parser.add_argument("--run-dir", required=True, type=Path)
    _add_lane_args(compare_parser)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command in {"run", "lanes"}:
        # Before any session: a name v0.7.0 removed would otherwise stop each session's run_agent.sh,
        # or, for one the adapter doesn't hand on, be ignored without a word (SPEC-009 RA-ENT-002).
        removed = settings.removed_env(os.environ)
        for warning in removed.warnings:
            print(warning, file=sys.stderr)
        if removed.refusals:
            for refusal in removed.refusals:
                print(f"stop: {refusal}", file=sys.stderr)
            return EX_CONFIG

    if args.command == "run":
        produce_submissions(args.run_dir, _instances_from_args(args), _build_adapter(args))
        print(f"Wrote submissions to {args.run_dir}")
        return 0

    if args.command == "eval":
        ProgramBenchEvalRunner(args.programbench_cmd, workers=args.workers, docker_cpus=args.docker_cpus).evaluate(args.run_dir)
        return 0

    if args.command == "score":
        report = score_and_write(args.run_dir)
        print(report.summary_table())
        return 0

    if args.command in {"lanes", "compare"}:
        from . import lanes as lanes_module

        if args.command == "compare":
            comparison = lanes_module.build_comparison(args.run_dir, args.lanes, args.repeats)
        else:
            error = lanes_usage_error(args)
            if error:
                parser.error(error)
            # Resolved once, so the judge and the lanes are handed the same environment.
            agent_env = resolve_agent_env(args.agent_env)
            try:
                stop_gate = build_stop_gate(args, agent_env)
            except ValueError as error:
                parser.error(str(error))
            tracer = experiment_telemetry(args)
            if tracer is None:
                return EX_CONFIG
            try:
                comparison = lanes_module.run_experiment(
                    run_dir=args.run_dir,
                    instances=_instances_from_args(args),
                    adapter_factory=lanes_module.default_adapter_factory(
                        repo_root=Path(args.repo_root),
                        agent_command_template=args.agent_cmd,
                        timeout_seconds=args.timeout,
                        env=agent_env,
                        cleanroom=args.cleanroom,
                        telemetry=tracer,
                    ),
                    repo_root=Path(args.repo_root),
                    lanes=args.lanes,
                    repeats=args.repeats,
                    eval_runner=(
                        ProgramBenchEvalRunner(args.programbench_cmd, workers=args.workers, docker_cpus=args.docker_cpus)
                        if args.eval
                        else None
                    ),
                    telemetry=tracer,
                    stop_gate=stop_gate,
                )
            finally:
                # Bounded, and an exporter failure never changes what the experiment recorded.
                tracer.flush()
        assert comparison is not None
        path = lanes_module.write_comparison(comparison, args.run_dir)
        print(lanes_module.render_comparison_markdown(comparison))
        print(f"Wrote {path}")
        return 0

    if args.command == "all":
        report = run_benchmark(
            run_dir=args.run_dir,
            instances=_instances_from_args(args),
            adapter=_build_adapter(args),
            eval_runner=ProgramBenchEvalRunner(args.programbench_cmd, workers=args.workers, docker_cpus=args.docker_cpus),
        )
        assert report is not None
        print(report.summary_table())
        return 0

    return 1  # pragma: no cover - argparse enforces a valid subcommand.


if __name__ == "__main__":
    sys.exit(main())
