#!/usr/bin/env bash
set -euo pipefail

# SPEC-005: the BOUNDROOM_* names replaced REPO_AUTOMATION_* in 0.3.0, and SPEC-009 RA-ENT-002
# stopped reading the old names in removed_release (keep it equal to REMOVED_ENV_RELEASE in
# settings.py). An old name still set, with its new name unset, would have chosen the runner, an
# executable or a mode, so it is refused rather than silently ignored. Beside its new name, even an
# empty one, it was already ignored, so it only warns. An empty old name changed nothing. The check
# runs after the arguments are read, so --help still prints the usage, which describes the removal.
removed_release="v0.7.0"
refuse_removed_name() {
  local removed_name="$1" new_name="$2"
  if [[ -z "${!removed_name:-}" ]]; then
    return 0
  fi
  if [[ -n "${!new_name+x}" ]]; then
    echo "warning: $removed_name was removed in $removed_release and is ignored; $new_name is set. Unset $removed_name." >&2
    return 0
  fi
  echo "$removed_name was removed in $removed_release and is no longer read; set $new_name instead, or unset $removed_name." >&2
  exit 78
}

usage() {
  cat >&2 <<'USAGE'
Usage: automation/supervisor/run_agent.sh \
  --repo-root PATH \
  --prompt-file PATH \
  --context-file PATH \
  --handoff-file PATH \
  --slice-id ID

automation/supervisor/run_agent.sh --repo-root PATH --sandbox-probe

Launch a fresh agent run for one supervisor-selected slice, or - with
--sandbox-probe - make one no-model terminal call through the composed Hermes
config to prove what the tools' default backend is, and exit.

Runner selection:
  The runner is the agent harness this invocation runs inside, one to one: from
  Codex it is Codex, from Claude Code Claude Code, from Hermes Hermes - the
  nearest enclosing one when they nest.
  BOUNDROOM_AGENT_RUNNER=auto|codex|claude|hermes (default: auto)
    auto      the enclosing harness; with none (CI, cron, a shell) this is an
              error, because there is no original agent to preserve.
    explicit  honoured when no harness encloses the invocation, or when it
              names the one that does; refused if it names a different one.
  BOUNDROOM_CODEX_BIN overrides the Codex executable.
  BOUNDROOM_CLAUDE_BIN overrides the Claude Code executable.
  BOUNDROOM_CLAUDE_PERMISSION_MODE overrides the Claude permission mode.
  BOUNDROOM_HERMES_BIN overrides the Hermes executable.
  BOUNDROOM_HERMES_USAGE_DIR collects a per-session usage and controls report.
  HERMES_REVISION is recorded in that report; set it to the pinned Hermes commit.
  HERMES_INFERENCE_PROVIDER and HERMES_INFERENCE_MODEL choose what Hermes talks to.

OWLORY_CODEX_BIN and the REPO_AUTOMATION_* names from before 0.3.0 were removed
in v0.7.0: one set while its BOUNDROOM_* name is unset stops this script with
exit 78. The supervisor exports only BOUNDROOM_SUPERVISOR_*.
USAGE
}

# The agent harness this invocation runs inside, by its nearest ancestor that is one - codex,
# claude, hermes - or nothing. Nearest, because harnesses nest: Claude Code driving a Hermes
# session that calls this is Hermes's call. That is also why inherited markers such as CLAUDECODE
# are not consulted: a Hermes child inherits them from the Claude Code above it, and an
# environment variable cannot say how far up it was set.
originating_harness() {
  local pid="${PPID:-}"
  local hops=0
  local name=""

  # ponytail: bounded walk, so a ps that reports a cycle cannot hang the wrapper.
  while [[ -n "$pid" && "$pid" != "0" && "$hops" -lt 64 ]]; do
    name="$(harness_named_by "$pid")"
    if [[ -n "$name" ]]; then
      printf '%s\n' "$name"
      return 0
    fi
    pid="$(ps -o ppid= -p "$pid" 2>/dev/null | tr -d ' ' || true)"
    hops=$((hops + 1))
  done
}

# Which harness a process *is*, judged by the executable's own name and never by a substring of
# its command line: `headroom wrap claude` is a wrapper, and a path under ~/.claude is not Claude
# Code. comm is the executable (a full path on macOS, so a versioned Claude Code binary reads as
# 2.1.3 there); argv[0] keeps the name it was launched by. An interpreter runs the harness as its
# first argument - Codex under node, Hermes under python - so that argument is the name there.
harness_named_by() {
  local comm=""
  local args=""
  local first=""
  local second=""
  local candidate=""

  comm="$(ps -o comm= -p "$1" 2>/dev/null || true)"
  args="$(ps -o args= -p "$1" 2>/dev/null || true)"
  # ponytail: args split on whitespace, so an interpreter whose script path holds a space is
  # missed; comm still identifies native executables whatever their path.
  read -r first second _ <<<"$args" || true
  case "${first##*/}" in
    node | nodejs | bun | deno | python | python3 | python3.*) second="${second##*/}" ;;
    *) second="" ;;
  esac
  for candidate in "${comm##*/}" "${first##*/}" "$second"; do
    case "$candidate" in
      codex | claude | hermes)
        printf '%s\n' "$candidate"
        return 0
        ;;
    esac
  done
}

command_exists() {
  command -v "$1" >/dev/null 2>&1
}

# sha256sum on Linux, shasum on macOS. Both CI and a developer laptop run this script.
sha256_of() {
  if command_exists sha256sum; then
    sha256sum "$1" | cut -d' ' -f1
  else
    shasum -a 256 "$1" | cut -d' ' -f1
  fi
}

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

select_agent_runner() {
  local requested_runner="$1"
  local harness="$2"

  case "$requested_runner" in
    auto | codex | claude | hermes) ;;
    *)
      echo "Unsupported BOUNDROOM_AGENT_RUNNER: $requested_runner" >&2
      echo "Expected one of: auto, codex, claude, hermes." >&2
      return 64
      ;;
  esac

  if [[ -n "$harness" ]]; then
    if [[ "$requested_runner" != "auto" && "$requested_runner" != "$harness" ]]; then
      echo "Refusing BOUNDROOM_AGENT_RUNNER=$requested_runner inside $harness: a run started from $harness is run by $harness." >&2
      echo "Unset BOUNDROOM_AGENT_RUNNER, or invoke this outside any agent harness." >&2
      return 78
    fi
    printf '%s\n' "$harness"
    return 0
  fi

  # Headless: CI, cron, a plain shell. There is no original agent to preserve, so whichever CLI
  # happens to be installed is not an answer - picking one is what let a Hermes-originated run
  # launch Codex.
  if [[ "$requested_runner" == "auto" ]]; then
    echo "No enclosing agent harness (Codex, Claude Code or Hermes) to inherit the runner from." >&2
    echo "Set BOUNDROOM_AGENT_RUNNER=codex|claude|hermes to choose one explicitly." >&2
    return 78
  fi
  printf '%s\n' "$requested_runner"
}

repo_root=""
prompt_file=""
context_file=""
handoff_file=""
slice_id=""
sandbox_probe=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --repo-root)
      repo_root="${2:-}"
      shift 2
      ;;
    --prompt-file)
      prompt_file="${2:-}"
      shift 2
      ;;
    --context-file)
      context_file="${2:-}"
      shift 2
      ;;
    --handoff-file)
      handoff_file="${2:-}"
      shift 2
      ;;
    --slice-id)
      slice_id="${2:-}"
      shift 2
      ;;
    --sandbox-probe)
      sandbox_probe=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown argument: $1" >&2
      usage
      exit 64
      ;;
  esac
done

for removed_suffix in AGENT_RUNNER CODEX_BIN CLAUDE_BIN CLAUDE_PERMISSION_MODE HERMES_BIN HERMES_USAGE_DIR \
  HERMES_TRANSPORT HERMES_MAX_TURNS HERMES_SANDBOX_IMAGE HERMES_PYTHON SANDBOX_PROBE_COMMAND; do
  refuse_removed_name "REPO_AUTOMATION_$removed_suffix" "BOUNDROOM_$removed_suffix"
done
unset removed_suffix
refuse_removed_name OWLORY_CODEX_BIN BOUNDROOM_CODEX_BIN

# The probe launches no session, so it needs none of a session's inputs - only the
# workspace whose sandbox it is asking about.
if [[ -z "$repo_root" ]] || [[ "$sandbox_probe" == "0" &&
  (-z "$prompt_file" || -z "$context_file" || -z "$handoff_file" || -z "$slice_id") ]]; then
  echo "Missing required supervisor agent launch argument." >&2
  usage
  exit 64
fi

# -e, not -d: in a linked worktree, such as a supervised lane's, .git is a file naming the real one.
if [[ ! -e "$repo_root/.git" ]]; then
  echo "Repo root is not a Git checkout: $repo_root" >&2
  exit 66
fi

if [[ "$sandbox_probe" == "1" ]]; then
  # A Hermes sandbox is the only thing there is to probe; no other runner has one. Not a runner
  # choice either: the probe makes one no-model terminal call and launches no agent, so the
  # one-to-one rule has nothing to apply to.
  agent_runner_override="hermes"
fi

if [[ "$sandbox_probe" == "0" ]] && [[ ! -f "$prompt_file" ]]; then
  echo "Prompt file does not exist: $prompt_file" >&2
  exit 66
fi

if [[ "$sandbox_probe" == "0" ]] && [[ ! -f "$context_file" ]]; then
  echo "Context file does not exist: $context_file" >&2
  exit 66
fi

if [[ "$sandbox_probe" == "0" ]] && [[ -e "$handoff_file" ]]; then
  echo "Refusing to overwrite existing handoff file: $handoff_file" >&2
  exit 73
fi

codex_bin="${BOUNDROOM_CODEX_BIN:-codex}"
claude_bin="${BOUNDROOM_CLAUDE_BIN:-claude}"
hermes_bin="${BOUNDROOM_HERMES_BIN:-hermes}"
agent_runner="${agent_runner_override:-$(select_agent_runner "${BOUNDROOM_AGENT_RUNNER:-auto}" "$(originating_harness)")}"

export BOUNDROOM_SUPERVISOR_CONTEXT_FILE="$context_file"
export BOUNDROOM_SUPERVISOR_HANDOFF_FILE="$handoff_file"
export BOUNDROOM_SUPERVISOR_SLICE_ID="$slice_id"

cd "$repo_root"

case "$agent_runner" in
  codex)
    if ! command_exists "$codex_bin"; then
      echo "Codex CLI not found. Set BOUNDROOM_CODEX_BIN, or install codex." >&2
      exit 69
    fi
    exec "$codex_bin" --ask-for-approval never exec \
      -C "$repo_root" \
      --sandbox workspace-write \
      - < "$prompt_file"
    ;;
  claude)
    if ! command_exists "$claude_bin"; then
      echo "Claude Code CLI not found. Set BOUNDROOM_CLAUDE_BIN or install claude." >&2
      exit 69
    fi
    if [[ -n "${BOUNDROOM_CLAUDE_RUNNER_SETTINGS:-}" ]]; then
      # A runner profile chosen by the supervisor (SPEC-008): its mode, its per-slice settings file
      # (or the operator's own, for custom, whose file sets the mode) and a budget cap.
      profile_args=(--settings "$BOUNDROOM_CLAUDE_RUNNER_SETTINGS" --max-budget-usd "${BOUNDROOM_CLAUDE_RUNNER_BUDGET_USD:-5}")
      if [[ -n "${BOUNDROOM_CLAUDE_RUNNER_MODE:-}" ]]; then
        profile_args+=(--permission-mode "$BOUNDROOM_CLAUDE_RUNNER_MODE")
      fi
      exec "$claude_bin" --print \
        --input-format text \
        --no-session-persistence \
        "${profile_args[@]}" \
        --add-dir "$repo_root" \
        < "$prompt_file"
    fi
    exec "$claude_bin" --print \
      --input-format text \
      --no-session-persistence \
      --permission-mode "${BOUNDROOM_CLAUDE_PERMISSION_MODE:-bypassPermissions}" \
      --add-dir "$repo_root" \
      < "$prompt_file"
    ;;
  hermes)
    if ! command_exists "$hermes_bin"; then
      echo "Hermes CLI not found. Set BOUNDROOM_HERMES_BIN or install hermes." >&2
      exit 69
    fi
    # Reproduce the deployed Hermes posture, then subtract what would contaminate a lane.
    #
    # NOT --safe-mode. That flag sets three independent controls at once, and one of them,
    # HERMES_IGNORE_USER_CONFIG, discards config.yaml and falls back to Hermes' built-in
    # defaults - 10 concurrent delegation children, an enabled orchestrator, background
    # review on. A benchmark that ran on those defaults would not be measuring the harness
    # anyone operates. So set the other two directly and leave the config loading:
    #
    #   HERMES_SAFE_MODE=1   plugins, MCP servers, outbound webhooks, shell hooks
    #   --ignore-rules       AGENTS.md, SOUL.md, .cursorrules, memory, preloaded skills
    #   config.yaml          honoured - this is the posture under test
    export HERMES_SAFE_MODE=1
    # Where the tools actually run. --in changes the process directory, but the terminal,
    # file and code_execution tools resolve their own working directory and prefer
    # TERMINAL_CWD to it. Left unset, a session edits files outside the checkout it was
    # handed: a benchmark cell then archives an empty workspace, scores compile_failed,
    # and the next cell inherits the last one's files from wherever the tools defaulted to.
    export TERMINAL_CWD="$repo_root"
    # Harmless, and kept for that reason alone - it does not make a killed session
    # readable. Under --oneshot, Hermes' own hermes_cli/oneshot.py redirects stdout AND
    # stderr to /dev/null for the whole turn and writes the final response to the real
    # stdout only after the turn returns, so a session killed at its phase ceiling archives
    # a 0-byte log whatever the buffering is. That is what runs 35715428932, 35736569601
    # and 35788842735 recorded. The stream-json transport below is the way to see inside.
    export PYTHONUNBUFFERED=1
    # Pin the toolset: the default CLI set hands the model delegate_task, memory,
    # session_search and the skills tools, so a session could spawn a second agent, keep
    # state for the next one, or load a skill of its own choosing - none of which is the
    # treatment the caller administered.
    hermes_toolsets="terminal,file,code_execution,todo"
    # One throwaway HERMES_HOME per invocation. sessions/ and memories/ are per-home, so a
    # shared one would let a later session read what an earlier one saw - and a measurement
    # of what compaction drops is worthless if the dropped context can be recalled.
    # ponytail: left for the OS to reap, like the workspace dirs the adapter makes.
    HERMES_HOME="$(mktemp -d "${TMPDIR:-/tmp}/boundroom-hermes-XXXXXX")"
    export HERMES_HOME
    # Diagnostic transport, not a benchmark setting. --oneshot is what every A-E run has
    # been measured on and stays the default; stream-json routes through `hermes chat`
    # instead, which is a different execution path in the agent, so a session produced this
    # way answers "what did the turn do before it died" and is never a lane result.
    hermes_transport="${BOUNDROOM_HERMES_TRANSPORT:-oneshot}"
    case "$hermes_transport" in
      oneshot | stream-json) ;;
      *)
        echo "Unsupported BOUNDROOM_HERMES_TRANSPORT: $hermes_transport" >&2
        echo "Expected one of: oneshot, stream-json." >&2
        exit 64
        ;;
    esac

    hermes_config="$script_dir/hermes-benchmark.yaml"
    if [[ ! -f "$hermes_config" ]]; then
      echo "Hermes benchmark config not found: $hermes_config" >&2
      exit 69
    fi
    cp "$hermes_config" "$HERMES_HOME/config.yaml"
    # Stop the session after N tool-calling iterations. Diagnostic only: this is how the
    # first-turn accounting slice reads its token counts as soon as one provider turn has
    # completed, instead of waiting out a whole research phase.
    #
    # stream-json only, and refused rather than ignored on the other transport. At the
    # pinned revision the cap cannot reach a --oneshot session at all: hermes_cli/oneshot.py
    # builds its AIAgent without passing max_iterations, so run_agent.py's default of
    # sys.maxsize stands, and the three ways to set it - the --max-turns flag,
    # agent.max_turns in config.yaml, and HERMES_MAX_ITERATIONS - are all read in
    # cli_init_mixin._init_turn_limits, on the chat path, which --oneshot bypasses
    # ("Bypasses cli.py entirely"). A receipt saying max_turns=1 over a session that ran to
    # the wall clock is worse than no cap at all, so this exits instead.
    max_turns="${BOUNDROOM_HERMES_MAX_TURNS:-}"
    if [[ -n "$max_turns" ]]; then
      case "$max_turns" in
        '' | *[!0-9]* | 0)
          echo "BOUNDROOM_HERMES_MAX_TURNS must be a positive integer: $max_turns" >&2
          exit 64
          ;;
      esac
      if [[ "$hermes_transport" != "stream-json" ]]; then
        echo "BOUNDROOM_HERMES_MAX_TURNS is only honoured on the stream-json transport;" >&2
        echo "the pinned --oneshot path ignores every turn cap. Got: $hermes_transport." >&2
        exit 64
      fi
    fi
    # The model-facing sandbox, when the caller built one. The adapter materializes the
    # ProgramBench cleanroom into the workspace and names the image here; TERMINAL_CWD
    # above is that workspace, which Hermes bind-mounts at /workspace inside the image.
    # Unset, the session runs on the local filesystem exactly as it always has.
    sandbox_image="${BOUNDROOM_HERMES_SANDBOX_IMAGE:-}"
    sandbox_image_id=""
    sandbox_backend="local"
    if [[ -n "$sandbox_image" ]]; then
      hermes_sandbox_config="$script_dir/hermes-cleanroom.yaml"
      if [[ ! -f "$hermes_sandbox_config" ]]; then
        echo "Hermes cleanroom config not found: $hermes_sandbox_config" >&2
        exit 69
      fi
      # A `-v` spec is colon-separated, so a workspace path containing one would bind
      # something else entirely. mktemp never produces one; refuse rather than guess.
      case "$repo_root" in
        *:*)
          echo "Workspace path contains a colon and cannot be bind-mounted: $repo_root" >&2
          exit 78
          ;;
      esac
      {
        printf '\n'
        cat "$hermes_sandbox_config"
        printf '  docker_image: "%s"\n' "$sandbox_image"
        # Per-cell, so it is appended here rather than kept in the fragment. Explicit
        # because `docker_mount_cwd_to_workspace` only binds the CLI parent's "default"
        # backend: a session-scoped task id - which is what every tool call in an agent
        # turn carries - is refused the TERMINAL_CWD-derived mount and would get a tmpfs.
        # An entry ending in :/workspace is honoured for every task id.
        printf '  docker_volumes: ["%s:/workspace"]\n' "$repo_root"
      } >> "$HERMES_HOME/config.yaml"
      sandbox_backend="docker"
      # Which bytes ran, not which tag was requested: a tag is repointed, a digest is not.
      sandbox_image_id="$(docker image inspect --format '{{.Id}}' "$sandbox_image" 2>/dev/null || true)"
    fi
    if [[ "$sandbox_probe" == "1" ]]; then
      # The pre-budget proof, with no model in the loop: one terminal call through the
      # config composed immediately above, so what it exercises is the configuration the
      # next invocation gets rather than a restatement of it.
      #
      # Hermes builds one backend per task id, and the benchmark posture gives the agent
      # two of them: the CLI parent's "default" backend (task_id=None), and - because
      # `container_persistent: false` turns on per-session isolation - a session-scoped one
      # that every tool call inside an agent turn resolves to. They take different paths
      # through the mount logic, so both are probed. Run 36485906813 is why: the default
      # backend had the cleanroom at /workspace and the session-scoped one had a tmpfs.
      if [[ -z "$sandbox_image" ]]; then
        echo "--sandbox-probe needs BOUNDROOM_HERMES_SANDBOX_IMAGE; there is no sandbox to probe." >&2
        exit 78
      fi
      # Hermes' own interpreter, not this shell's: the tools are importable only from the
      # venv it was installed into, and importing them is what routes through config.yaml.
      probe_python="${BOUNDROOM_HERMES_PYTHON:-$(dirname "$(command -v "$hermes_bin")")/python}"
      if [[ ! -x "$probe_python" ]]; then
        echo "Hermes interpreter not found: $probe_python. Set BOUNDROOM_HERMES_PYTHON." >&2
        exit 69
      fi
      probe_log="/dev/null"
      if [[ -n "${BOUNDROOM_HERMES_USAGE_DIR:-}" ]]; then
        mkdir -p "$BOUNDROOM_HERMES_USAGE_DIR"
        probe_log="$BOUNDROOM_HERMES_USAGE_DIR/sandbox-probe.log"
      fi
      # Proves Hermes was handed the workspace the cleanroom already verified: where am I,
      # is the reference binary here, is this the image's own Git worktree. Three facts,
      # one exit status, no model tokens.
      #
      # Deliberately not a documentation check. cleanroom.py owns that invariant and owns
      # it generically - it discovers docs by type and convention (man pages, extensionless
      # README and FAQ), refuses any image whose list comes back empty, and records the
      # exact filenames in the receipt. `test -f README.md` here was a second, weaker copy
      # of that contract, and it refused cmatsuoka__figlet.202a0a8 - which ships FAQ,
      # README and figlet.6 - aborting all of run 36724292484 over a filename.
      export BOUNDROOM_SANDBOX_PROBE_COMMAND="${BOUNDROOM_SANDBOX_PROBE_COMMAND:-pwd && test -x ./executable && test -d .git}"
      set +e
      "$probe_python" - <<'PROBE' 2>&1 | tee "$probe_log"
import json
import os
import sys
import uuid

# Before importing the tool: this is the bridge that turns the `terminal.*` keys of
# config.yaml into the TERMINAL_* env vars terminal_tool actually reads. Skipping it
# would run the probe on Hermes' defaults and prove nothing about the composed config.
from hermes_cli.config import apply_terminal_config_to_env

apply_terminal_config_to_env()

from tools.terminal_tool import terminal_tool

command = os.environ["BOUNDROOM_SANDBOX_PROBE_COMMAND"]
# The rendezvous with SandboxWitness, composed per call rather than folded into the
# command above: that command is the cleanroom contract and stays readable as one, while
# this only decides when the container may be torn down. `container_persistent: false`
# gives the session-scoped backend a container that lives exactly as long as this exec,
# and in run 37275443406 that was 267ms against a 500ms poll - so the witness missed a
# backend that had just reported /workspace sound, and the cell was refused for it.
# Waiting by call number, not by task id: the witness writes the marker the moment it has
# recorded a container, and only this side knows which of the two calls it is in.
barrier = os.environ.get("BOUNDROOM_SANDBOX_PROBE_BARRIER", "")
barrier_seconds = int(os.environ.get("BOUNDROOM_SANDBOX_PROBE_BARRIER_SECONDS", "15"))


def held_open(release):
    """The cleanroom checks, then a bounded wait for this container to be inspected."""
    if not barrier:
        return command
    marker = f"{barrier}/released-{release}"
    return (
        f"{command} && {{ waited=0; while [ ! -e {marker} ]; do waited=$((waited+1)); "
        f'if [ "$waited" -gt {barrier_seconds} ]; then '
        f'echo "sandbox-probe: no witness recorded this container within {barrier_seconds}s" >&2; '
        "exit 75; fi; sleep 1; done; }"
    )


failed = False
for release, task_id in enumerate((None, f"probe-{uuid.uuid4()}"), start=1):
    answer = json.loads(terminal_tool(held_open(release), task_id=task_id))
    print(json.dumps({"task_id": task_id or "default", "result": answer}))
    failed = failed or answer.get("exit_code") != 0
sys.exit(1 if failed else 0)
PROBE
      probe_status=${PIPESTATUS[0]}
      set -e
      exit "$probe_status"
    fi
    hermes_args=(--ignore-rules --in "$repo_root" --toolsets "$hermes_toolsets")
    if [[ "$hermes_transport" == "stream-json" ]]; then
      # `chat` is the only path that carries the JSONL emitter; --format implies --quiet and
      # requires -q, so the prompt moves off --oneshot onto --query.
      hermes_args=(chat "${hermes_args[@]}" --format stream-json)
      hermes_prompt_flag="--query"
      # The flag, not config: _CHAT_PASSTHROUGH carries max_turns into the CLI, which passes
      # it to AIAgent as max_iterations (cli_agent_setup_mixin.py:664). Nothing is written
      # into hermes-benchmark.yaml, because that file is the posture every A-E lane shares
      # and a lane must not be capped at one turn.
      if [[ -n "$max_turns" ]]; then
        hermes_args+=(--max-turns "$max_turns")
      fi
      # The model travels as a flag here for the same reason, and it is not optional: the
      # chat path is the one transport that never reads HERMES_INFERENCE_MODEL.
      # cli_init_mixin.py resolves the model as `model or config.model.default or ""`, under a
      # comment saying the environment is deliberately not consulted, so an unflagged chat
      # session falls through to Hermes' own default. Run 36822804022 asked for z-ai/glm-5.3
      # on this transport, emitted system/init.model "", and was billed
      # nvidia/nemotron-3-ultra-550b-a55b. The flag is consumed - cmd_chat passes args.model
      # into cli_main, and _CHAT_PASSTHROUGH carries provider beside max_turns. Still nothing
      # in hermes-benchmark.yaml: the workflow's `model` input is the experiment's control and
      # has to stay dispatchable, while that file stays the posture every lane shares.
      if [[ -n "${HERMES_INFERENCE_MODEL:-}" ]]; then
        hermes_args+=(--model "$HERMES_INFERENCE_MODEL")
      fi
      # Provider does fall back to the env var inside cli_init_mixin, so this is belt and
      # braces - but the ledger is asserted on the pair, and a request that can be stated two
      # ways should be stated the same way on both transports.
      if [[ -n "${HERMES_INFERENCE_PROVIDER:-}" ]]; then
        hermes_args+=(--provider "$HERMES_INFERENCE_PROVIDER")
      fi
      # Removes the one avoidable difference from --oneshot, which sets this itself. Without
      # it `hermes chat -q` takes the unattended path, and approvals.single_query_mode
      # defaults to deny, so execute_code answers BLOCKED and the diagnostic measures a
      # session working around a refusal instead of one doing the work. In the pinned agent
      # tools/approval.py checks _yolo_active() before that unattended branch, and freezes
      # the value from the environment at import - so exporting it here, before the process
      # starts, is the only assignment that can take effect. Catastrophic commands still
      # stop at the hardline floor, which runs ahead of this, and the session is in a
      # network-none disposable container either way.
      export HERMES_YOLO_MODE=1
    else
      hermes_prompt_flag="--oneshot"
    fi
    session_stem=""
    if [[ -n "${BOUNDROOM_HERMES_USAGE_DIR:-}" ]]; then
      mkdir -p "$BOUNDROOM_HERMES_USAGE_DIR"
      session_stem="$BOUNDROOM_HERMES_USAGE_DIR/$(date -u +%Y%m%dT%H%M%SZ)-$$"
      # --usage-file is documented as having no effect outside -z/--oneshot, so the
      # stream-json transport gets no usage report rather than an empty one that would read
      # like a session which spent nothing. The controls below record which path ran, so a
      # missing usage report on a probe is a stated property and not an unexplained gap.
      if [[ "$hermes_transport" == "oneshot" ]]; then
        hermes_args+=(--usage-file "$session_stem.usage.json")
      fi
      # The usage report says what the session spent; it does not say what the session was
      # allowed to do. Record the controls beside it, from the same variables that set them,
      # and hash the config so a cell states exactly which posture produced it. The hash is
      # of the file Hermes loaded, not of the template it was copied from: under a cleanroom
      # cell the sandbox block is appended after the copy, and a template hash would
      # describe a configuration that never ran.
      config_sha="$(sha256_of "$HERMES_HOME/config.yaml")"
      # Requested is not effective. `--toolsets` is what this invocation asked for; nothing
      # here observes what the session got, so effective_tools stays null rather than
      # restating the request as though it had been confirmed. refused_tools is for refusals
      # this harness knows it caused by configuration - both transports now run with
      # HERMES_YOLO_MODE=1, so neither is expected to refuse a pinned tool, and an actual
      # refusal is evidence in the stream rather than a prediction made here.
      requested_toolsets="$(printf '%s' "$hermes_toolsets" | sed 's/[^,]*/"&"/g')"
      refused_tools='[]'
      if [[ "$hermes_transport" == "stream-json" ]]; then
        tool_observation="read the JSONL: every tool_use and tool_result is recorded there"
      else
        tool_observation="not observed: --oneshot leaves no tool-level transcript"
      fi
      cat > "$session_stem.controls.json" <<CONTROLS
{"runner":"hermes",
 "hermes_revision":"${HERMES_REVISION:-unknown}",
 "config_profile":"kanban-benchmark-v1",
 "config_sha256":"$config_sha",
 "safe_mode_env":true,
 "ignore_rules":true,
 "ignore_user_config":false,
 "requested_toolsets":[$requested_toolsets],
 "effective_tools":null,
 "refused_tools":$refused_tools,
 "tool_observation":"$tool_observation",
 "transport":"$hermes_transport",
"max_turns":${max_turns:-null},
 "provider":"${HERMES_INFERENCE_PROVIDER:-}",
 "model":"${HERMES_INFERENCE_MODEL:-}",
 "sandbox":{"backend":"$sandbox_backend",
            "image":"$sandbox_image",
            "image_id":"$sandbox_image_id",
            "network":"$([[ "$sandbox_backend" == docker ]] && echo none || echo host)",
            "workspace":"$([[ "$sandbox_backend" == docker ]] && echo /workspace || echo "$TERMINAL_CWD")",
            "credentials_forwarded":[]},
 "slice_id":"$slice_id",
 "hermes_home":"$HERMES_HOME",
 "terminal_cwd":"$TERMINAL_CWD"}
CONTROLS
    fi
    if [[ -z "$session_stem" ]]; then
      exec "$hermes_bin" "${hermes_args[@]}" "$hermes_prompt_flag" "$(cat "$prompt_file")"
    fi
    if [[ "$hermes_transport" == "stream-json" ]]; then
      # stdout is the event stream and stderr is diagnostics plus the session id, so they go
      # to separate files: the JSONL stays byte for byte what Hermes emitted, and .log stays
      # the file the provider-failure classifier reads. The emitter flushes every line, so
      # unlike --oneshot a turn killed at its ceiling leaves everything it did up to then.
      set +e
      "$hermes_bin" "${hermes_args[@]}" "$hermes_prompt_flag" "$(cat "$prompt_file")" \
        2> "$session_stem.log" | tee "$session_stem.stream.jsonl"
      hermes_status=${PIPESTATUS[0]}
      set -e
      exit "$hermes_status"
    fi
    # Keep the session's own output beside its reports. The usage report says whether the
    # session failed, never why: a provider that refuses to serve (429, exhausted retries)
    # and an agent that simply did badly both land as a failed turn with no model. The
    # caller needs that difference to tell a treatment effect from a provider outage, and
    # the terminal line naming it is only ever printed. Teed, so the job log still streams
    # live, and not exec'd, so the tee has flushed the last block before the caller reads.
    set +e
    "$hermes_bin" "${hermes_args[@]}" --oneshot "$(cat "$prompt_file")" 2>&1 | tee "$session_stem.log"
    # The session's status, not the tee's: a logging failure is not a phase failure.
    hermes_status=${PIPESTATUS[0]}
    set -e
    exit "$hermes_status"
    ;;
esac
