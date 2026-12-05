# Effectiveness Benchmark

The effectiveness benchmark measures how good the harness is at producing *working*
code — not how fast its functions run. It uses
[ProgramBench](https://github.com/facebookresearch/ProgramBench): the harness rebuilds
real programs from scratch and is scored by ProgramBench's black-box test suites.

## What it measures

For each ProgramBench instance the harness attempts a rebuild; ProgramBench then runs
the program's hidden test suite. The report (`effectiveness-report.json`) aggregates:

- **resolve rate** — fraction of instances where every test passed (`pass_fraction >= 1.0`).
- **near-resolve rate** — fraction with `pass_fraction >= 0.95`.
- **mean pass fraction** — average test pass fraction across instances.
- **error counts** — ProgramBench `error_code`s (e.g. `copy_executable_failed`), per instance.

## Architecture

| Component | Role | Containers? |
|-----------|------|-------------|
| `automation/benchmark/adapter.py` | Drives the supervisor loop (`run_next` + `run_agent.sh`) to rebuild a program in a local workspace and archive it as `submission.tar.gz` | No |
| `automation/benchmark/evalrunner.py` | `ProgramBenchEvalRunner` shells out to `programbench eval` (authoritative test run) | **Yes** (amd64) |
| `automation/benchmark/scoring.py` | Reduces eval JSON to the effectiveness report | No |
| `automation/benchmark/cleanroom.py` | Materializes ProgramBench's inference cleanroom into the cell workspace and proves what is in it | **Yes** (amd64) |
| `automation/benchmark/run.py` | CLI + orchestrator (`run` / `eval` / `score` / `all`) | only `eval`/`all`, and `--cleanroom` |

By default the agent rebuilds on the local filesystem and Docker is used only by the
`eval` step. With `--cleanroom` the agent's own tools run inside ProgramBench's cleanroom
image too — the inference environment the benchmark is supposed to measure, described
below. Either way the scoring, orchestration and adapter code is unit-tested with no
Docker and no LLM.

## Running it

### Score existing eval output (no Docker)

```shell
uv run python -m automation.benchmark score --run-dir path/to/run-dir
```

### Full run (rebuild → eval → score)

`eval` needs Docker and the amd64 cleanroom images, so run it on a native x86_64 Linux
host (or in CI).

The benchmark drives Hermes, which reaches NVIDIA directly: provider and model are
first-class flags, so nothing has to be translated through a second vendor's config file
or wire protocol. `BOUNDROOM_AGENT_RUNNER=codex|claude` still work; they are just
more setup for the same thing.

The runner is set explicitly because a benchmark host is headless: the wrapper inherits its
runner from an enclosing agent harness, and CI has none, so there it must be named. The same
command run from inside Claude Code or Codex is refused (exit 78) - a run started from one
agent is run by that agent - so launch local benchmark runs from a plain shell.

```shell
export BOUNDROOM_AGENT_RUNNER=hermes
export HERMES_INFERENCE_PROVIDER=nvidia
export HERMES_INFERENCE_MODEL=moonshotai/kimi-k3
export NVIDIA_API_KEY="$NVIDIA_API_KEY"

uv run python -m automation.benchmark all --run-dir out --all --cleanroom \
  --agent-env NVIDIA_API_KEY --agent-env NVIDIA_BASE_URL
```

The first four are read by `run_agent.sh` and inherited automatically. `NVIDIA_API_KEY` is
not, which is what `--agent-env` is for — see below.

### What a session inherits

A cell exists to run model-authored commands. It used to be launched with the whole
launcher environment, so every session was handed whatever the operator happened to have
exported: provider keys for other vendors, `GH_TOKEN`, cloud credentials, `SSH_AUTH_SOCK`.
None of that rebuilds a C repository.

A session now inherits exactly the variables `automation/supervisor/run_agent.sh` reads,
listed by literal name in `adapter.INHERITED_ENV_NAMES`:

```text
PATH  HOME  TMPDIR  LANG  LC_ALL
BOUNDROOM_AGENT_RUNNER  BOUNDROOM_CODEX_BIN  BOUNDROOM_CLAUDE_BIN
BOUNDROOM_CLAUDE_PERMISSION_MODE  BOUNDROOM_HERMES_BIN  OWLORY_CODEX_BIN
HERMES_REVISION  HERMES_INFERENCE_PROVIDER  HERMES_INFERENCE_MODEL
CLAUDECODE  CLAUDE_CODE  CLAUDE_CODE_ENTRYPOINT
```

The old `REPO_AUTOMATION_*` runner names and `OWLORY_CODEX_BIN` are on the list too. They were removed in v0.7.0, and are handed on only so `run_agent.sh` refuses one an operator still sets, instead of the session quietly running another runner.

Names, never patterns. `BOUNDROOM_*` would ship the next variable somebody adds under
that prefix whatever ends up in it; the property worth having is that a variable nobody
considered is **absent**. `TERMINAL_CWD` and `HERMES_HOME` are deliberately not on the list:
the runner sets both per invocation, and inheriting either would point a session at the
previous cell's state.

Anything else a session needs is authorized one name at a time:

```shell
--agent-env NVIDIA_API_KEY --agent-env NVIDIA_BASE_URL
```

`--agent-env` takes a **variable name**, never `NAME=value` — a value on the command line is
readable in any process listing on the host, and in CI it lands in the job log. A name that is
not set in the environment is refused before the first agent launches, because a run that
reached the provider unauthenticated would score the outage as a lane effect.

**No refusal repeats any part of what you supplied.** Every one of them names the offending
argument by its position — `--agent-env argument #2 is not a variable name` — and nothing
else. Two earlier versions tried to quote back something safe, first the part before `=` and
then the leading variable-name prefix, and each leaked in turn: a credential put where a name
belongs is indistinguishable from a name by shape alone. If you need to know which argument,
count it on your own command line. The flag is
repeatable and applies to `run`, `all`, `lanes` and `probe`; in `lanes` every lane gets the same
selection, so what a lane can reach is not one of the things that varies between lanes.

Programmatic callers pass the same thing as `SupervisorAgentAdapter(env=...)`. That mapping
is the caller's authorization, so it is forwarded as given and wins over an inherited value
of the same name.

The wrapper reproduces the deployed Hermes posture and then subtracts what would
contaminate a lane. It deliberately does **not** pass `--safe-mode`. That flag sets three
independent controls at once, and one of them — `HERMES_IGNORE_USER_CONFIG` — discards
`config.yaml` and falls back to Hermes' built-in defaults. A benchmark run on those
defaults measures shipped Hermes, not the harness anyone operates:

| control | how | what it removes |
|---|---|---|
| `HERMES_SAFE_MODE=1` (env) | set by the wrapper | plugins, MCP servers, outbound webhooks, shell hooks |
| `--ignore-rules` | flag | `AGENTS.md`, `SOUL.md`, `.cursorrules`, memory, preloaded skills |
| `--toolsets` | flag | 51 of the 59 default tools, including `delegate_task`, `memory`, `session_search` |
| throwaway `HERMES_HOME` | per invocation | prior sessions and memories |
| `TERMINAL_CWD=<workspace>` (env) | set by the wrapper | work landing outside the cell's workspace |
| `automation/supervisor/hermes-benchmark.yaml` | copied into that home | *kept*: the deployed Kanban posture, narrowed to one worker |

`TERMINAL_CWD` is not decoration. `--in DIR` changes the process directory, but the
terminal, file and code_execution tools resolve their own working directory and prefer
`TERMINAL_CWD` to it. Left unset, a session writes outside the checkout it was handed:
the cell archives an empty workspace, ProgramBench scores it `compile_failed`, and the
next cell opens on top of the previous one's files. That is a silent result, not an
error, which is why the preflight now makes the agent write a file and checks where it
landed before any budget is spent.

The profile also sets `providers.nvidia.request_timeout_seconds` and
`stale_timeout_seconds` to 18000 (5 hours). The deployment reaches its model through a
LiteLLM gateway on `127.0.0.1`, which Hermes treats as a local endpoint: both stale
detectors are off and only the gateway's 5-hour cap applies. The benchmark calls NVIDIA
directly, where Hermes' defaults would cut a silent response at 90s non-streaming (up to
240s on large contexts) or 180s on a stream, then retry it. glm-5.3-flash, like glm-5.3, is
not on the pinned revision's reasoning-model list, so no floor raises those numbers. With both keys set, a
response is bounded by its phase budget alone. Runs before this change measured lanes
under the shorter cutoffs, so their call latencies and retry counts are not comparable.

When that preflight fails, it reads the authenticated `/v1/models` catalog and reports
**exact membership** of the requested id, not a sample of the catalogue:

```text
requested model: z-ai/glm-5.3
listed for this credential: yes | no | unknown, no catalog could be read (...)
catalog size for this credential: 78
matching z-ai models:
  z-ai/glm-5.3-flash
```

It used to print the first 40 ids alphabetically, which stopped inside `nvidia/*` — so for
a `z-ai` model it could never show the one id the failure was about, and run 36736351822's
`HTTP 403` went undiagnosed. `unknown` is a distinct answer from `no` on purpose: a catalog
we could not read is not a catalog that excludes the model. So `no` is withheld until the
response actually carries a `data` list — an NVIDIA error body like
`{"status": 403, "title": "Forbidden"}` is valid JSON with no catalogue in it, and reporting
that as an absent model would blame the missing model for the error that stopped us looking.
An empty `{"data": []}` is a real answer and still reads `no`.

This is diagnostic only, and deliberately weaker than the check above it. Membership in
`/models` is not a promise of service — the model turn that just failed remains the
authority on whether this credential can be served this model. The value it does have is
discriminating a credential that cannot see the model at all from one that sees it and is
refused anyway, which are different incidents with different fixes.

`HERMES_IGNORE_USER_CONFIG` is left unset, so the config profile loads. Its identity is
recorded as `config_profile` and `config_sha256` in each session's controls report.

A lane that spawned child agents would not be running the session the lane administered,
and a lane that wrote memories would hand the next cell context the treatment never gave
it. For the same reason each invocation gets a throwaway `HERMES_HOME`: sessions and
memories are per-home, and a measurement of what compaction drops is worthless if the
dropped context can be recalled.

Because the home is thrown away, it carries no `.env` — **credentials must come from the
environment**, not from `~/.hermes/.env`.

Hermes ignores config keys it does not recognise, so a key renamed upstream would leave a
control at its default while `run.json` claimed otherwise. The workflow checks every key in
the profile against the pinned revision's own `DEFAULT_CONFIG` before spending any budget.

Declared controls are not evidence, so each agent session also writes a usage report next
to the submission, under `agent-sessions/`, and every cell's `run.json` records both:

```text
agent_sessions[].usage      model and provider that served each turn, tokens, api_calls
agent_sessions[].controls   revision, config profile + hash, toolset, HERMES_HOME
```

`usage.auxiliary.api_calls` is the one that catches a second model answering alongside the
lane. The profile turns off background review and the title-generation model upgrade, so
a one-turn session reports zero — which makes it evidence rather than an assumption.

Check the agent before spending a matrix on it — a provider it cannot talk to turns every
cell into an agent error that looks like a harness failure. Use the agent itself rather
than a hand-written HTTP probe, which only proves whatever protocol the probe chose; one
such probe returned 200 while every agent session was failing:

```shell
BOUNDROOM_HERMES_USAGE_DIR=/tmp/preflight automation/supervisor/run_agent.sh \
  --repo-root /tmp/scratch-checkout --prompt-file /tmp/prompt.md \
  --context-file /tmp/context.json --handoff-file /tmp/handoff.json --slice-id preflight
```

Drive the wrapper rather than `hermes` directly: that is what a cell runs, so it exercises
the config profile, the toolset pin and the throwaway home along with transport and auth.

`--usage-file` names the model and provider that actually served the turn. Compare it with
what you asked for: a silent substitution turns a lane comparison into a comparison between
two different models.

```shell
uv pip install programbench
uv run python -m automation.benchmark all --run-dir out --all          # full set
uv run python -m automation.benchmark all --run-dir out --instances abishekvashok__cmatrix.5c082c6
```

> On Apple Silicon the cleanroom images run only under slow amd64 emulation; prefer an
> x86_64 host for real runs.

Eval containers are given the host's CPU count, capped at 10. Docker refuses a container
that asks for more CPUs than exist, which fails every container and produces no results,
so `--docker-cpus` only ever lowers that default.

## The inference environment (`--cleanroom`)

ProgramBench is a *rebuild* benchmark: the model gets a compiled program and whatever
documentation ships beside it, and has to produce sources that compile to a binary passing
the program's own black-box tests. Everything about that task is destroyed by an agent that
can read the upstream repository, so the environment is part of the measurement, not
plumbing around it. `--cleanroom` makes the cell run inference in ProgramBench's own
`task_cleanroom_v6` image instead of an empty local directory, and refuses the cell if the
environment does not match the contract.

What each cell does before its first agent turn (`automation/benchmark/cleanroom.py`):

1. Resolves the official image for the instance —
   `programbench/INSTANCE:task_cleanroom_v6`, where `INSTANCE` is the instance id with
   its `__` rewritten as `_1776_` (Docker repository names cannot hold `__`) — and records
   the image id, so `run.json` names the bytes that were used, not a tag that can move.
2. Copies the image's entire `/workspace` into a cell workspace that must be **empty**
   first: the reference `./executable`, the bundled documentation, and the one-commit Git
   repository the image ships, nothing curated, nothing added. A local cell gets a
   `git init` because `run_agent.sh` requires a worktree at the repo root; a cleanroom
   cell does not, and is refused if the image ships none. The harness does not create the
   environment it is supposed to be measuring.
3. Runs a probe container from that same image, on that same workspace, with
   `--network=none`, and reads back what it found: the executable is executable, the
   workspace is writable and a worktree, and `curl`, `wget`, `git ls-remote` and
   `getent hosts` all fail.
   The network mode is then read off the container that ran the probes rather than
   trusted from the flags that were passed to it.
4. Refuses the cell — `CleanroomError`, before any tokens are spent — on a non-empty
   destination, a missing reference binary, absent documentation, a missing Git worktree,
   a container that is not `NetworkMode=none`, any egress attempt that *succeeded*, or an
   image too thin for any probe to run at all.
   A cleanroom that could not be tested is not a tested cleanroom.

The receipt lands next to the submission as `cleanroom.json` and inside each lane cell's
record, so a scored result can be checked afterwards against the environment that produced
it.

The agent's session is then held in the same image. `run_agent.sh` appends
`automation/supervisor/hermes-cleanroom.yaml` to the Hermes profile and pins
`terminal.docker_image` to the instance's cleanroom image; at the pinned revision the
terminal, file and `code_execution` tools all route through one `docker exec` container,
so the three tool families the model is given share a single air-gapped workspace by
construction. `docker_network: false` is `--network=none`.

`docker_persist_across_processes: false` is what actually keeps one cell out of another
cell's container. At the pinned revision Hermes only forces per-session containers when a
session key is present, and a CLI session has none — its task id stays `default`, so the
configured value reaches `DockerEnvironment`. Reuse is then matched on task, profile and
egress labels plus the network mode, never on the image and never on the bind mount, and
an existing `--network=none` container is deliberately *kept* under `docker_network:
false`. Without this key a cell could attach to the previous cell's container, still
holding the previous instance's image and workspace mount. The key is absent from the
pinned `DEFAULT_CONFIG` but honoured through `TERMINAL_CONFIG_ENV_MAP`, which the CI
config check now knows about.

Configured is still not proved, so a **sandbox witness** watches from outside while the
session runs. It baselines the `hermes-agent=1` containers before the cell, polls for
every container that appears during it, and the moment one does writes
`agent-sessions/<session>.sandbox.json`. One record per container — task id, container id,
creation time, requested image, actual image id, `NetworkMode`, the `/workspace` mount's
source and rw flag, Hermes's own labels, `existed_in_baseline`, and `removed_after_exit` —
under one receipt:

```json
{"observed": true, "default_backend_verified": true, "session_backend_verified": true,
 "default_backend_removed_after_exit": true, "existing_containers": [],
 "containers": [{"task_id": "default", "...": "..."}]}
```

The witness also *removes* what a killed session left behind. A cell killed at its budget
ceiling takes Hermes's own cleanup with it, so the container it was working in survives,
along with whatever its last tool call started inside — a compile still burning the
runner's CPU while the next phase is measured on it. At the exit of **each** agent
invocation, not at the end of the lane, the witness issues `docker rm -f` against the
container ids **it saw**, never against a `hermes-agent=1` query: a broad sweep would also
take containers that were present before the cell and containers another cell is using.
Both facts survive in the record, since `removed_after_exit` is the only direct evidence
of `docker_persist_across_processes: false` there is:

| Hermes | `removed_after_exit` | `cleanup_attempted` | `removed_after_cleanup` |
| --- | --- | --- | --- |
| exited normally | `true` | `false` | `null` |
| was budget-killed | `false` | `true` | `true` |
| left something unremovable | `false` | `true` | `false` → **cell refused** |

After the reap, the witness hands the workspace back to the harness. The agent's tools run
as the image's root, so on a Linux runner every file and directory they create in the bind
mount is owned by root, and the harness's own writes between phases fail on it: run
40784747377 crashed installing `.rpi/build.sh` into the `.rpi` research had created, and
a restore after a budget kill deletes the agent's directories the same way. One
`docker run --rm --network none` of the cell's image, by id, runs
`chown -R -h <runner uid>:<gid> /workspace`; if it fails, the cell stops there with the
reason instead of failing later with a bare `PermissionError`. The agent is not run as the
host user instead: under `docker_run_as_host_user` the image has no writable `HOME` and
its root-owned toolchain caches refuse writes, which is not ProgramBench's environment.

Every container, not the first: Hermes builds one backend per `task_id`, and there are
three kinds. The system prompt's own probe gets `prompt-backend-probe`. The CLI parent's
tool calls get `default`. Every tool call *inside an agent turn* gets a session-scoped id,
because `container_persistent: false` keys the backend by session — and that third kind
reaches the mount logic by a different path, which is why the receipt scores it
separately. First-container-wins recorded the system prompt's and hid both others.
Written mid-session on purpose — a
cell killed at its budget ceiling takes its process group with it, and the container is
gone once it exits. The container's environment is never inspected, so the provider key
cannot reach the receipt.

The `default` backend is created by the model's *first tool call*, so a cell that spends
its budget before making one proves nothing about it. A **pre-budget default-backend
probe** asks directly instead, with no model in the loop: `run_agent.sh --sandbox-probe`
composes the same `HERMES_HOME/config.yaml`, exports the same `TERMINAL_CWD` and the same
sandbox image the session will get, then runs, under Hermes's own interpreter,
`apply_terminal_config_to_env()` followed by
`terminal_tool("pwd && test -x ./executable && test -d .git", ...)` twice: once with
`task_id=None`, once with a fresh `probe-<uuid>`, so both the `default` backend and the
session-scoped backend an agent turn uses are exercised. Going through the config file is
the point: that bridge is where `docker_persist_across_processes` takes effect. Its
receipt and output land in `agent-sessions/sandbox-probe.sandbox.json` and
`agent-sessions/sandbox-probe.log`.

The probe and the witness **synchronise**; the witness does not sample them. A probe
container exists for exactly one `docker exec` and nothing else, so whether the witness
caught it was a race against its own 500ms poll — and in run `37275443406` the
session-scoped container lived 267ms, so a cleanroom whose own probe had just reported both
backends sound was refused for the one nobody managed to inspect. Each probe call therefore
appends a barrier to the cleanroom checks: having proved `/workspace`, the command waits
for `/workspace/.sandbox-probe-barrier/released-<n>`, which the witness writes the moment
it has `docker inspect`ed and recorded the *n*th container. Then the command exits and
Hermes tears the container down as it always would. The wait is bounded at 15 seconds per
backend, so a witness that never records costs seconds and exits `75`, not a budget; and
`probe_sandbox` removes the barrier directory before the agent's turn, refusal or not,
because the workspace becomes the submission. It removes only a directory it created:
`mkdir(exist_ok=False)` establishes that ownership, and a pre-existing
`.sandbox-probe-barrier` refuses the cell untouched rather than being cleared out of the
way — the workspace is ProgramBench's input, not the harness's scratch space. What is proved is unchanged — the real
`container_persistent: false` backend, its real image, network mode and `/workspace` mount.
Only the order of inspection and teardown is. Shortening the poll was rejected: it buys a
faster coin flip, and a pre-budget proof that is nondeterministic is not a proof.

What it deliberately does **not** check is the documentation, because the cleanroom
preflight above already owns that invariant and owns it generically: it discovers docs by
type and convention — man pages, extensionless `README` and `FAQ` — refuses any image whose
list comes back empty, and records the exact filenames in the receipt. This probe's job is
narrower: prove Hermes was handed that already-verified workspace. A `test -f README.md`
here was a second, weaker copy of the same contract, and it refused
`cmatsuoka__figlet.202a0a8` — which ships `FAQ`, `README` and `figlet.6` — which aborted all
of run 36724292484, 35 sound cells in, over a filename.
`BOUNDROOM_SANDBOX_PROBE_COMMAND` overrides the command for a one-off diagnostic.

The cell is refused before the budget is spent unless both probes exit 0 and the witness
saw, for each of the two backends, a container with the cleanroom image id,
`NetworkMode=none`, `/workspace` bound rw from this cell's own `pb-*` workspace, and
`existed_in_baseline: false` — and unless every container it saw is **gone** from `docker
ps -a --filter label=hermes-agent=1` once the probe process exits. That last check is the
runtime reading of `docker_persist_across_processes: false`: a container the daemon still
lists is one the next process attaches to by label, whatever the config file says.

Probing both backends is not belt-and-braces. Run 36485906813 passed every `default` check
and still handed the model an empty tmpfs: `docker_mount_cwd_to_workspace` derives the
bind from `TERMINAL_CWD`, and the pinned revision's `_resolve_task_host_cwd` deliberately
refuses to do that for a session-scoped container, since the env var outlives the session
that set it and reusing it could leak the previous session's directory. `run_agent.sh`
therefore appends an explicit `docker_volumes: ["<workspace>:/workspace"]` to the composed
config, which applies to every task id, and the probe now covers the path that caught it.

The same refusal applies to the session's own witness: a container running another image,
not `NetworkMode=none`, with `/workspace` from somewhere other than that cell's workspace
or mounted read-only, or no container at all while one of Hermes's was already present —
the shape of a reused container. A session that simply never called a tool creates none,
which is a fact about the model's turn rather than the sandbox: that records
`{"observed": false}` and scores normally.

Credentials stay host-side: `NVIDIA_API_KEY` is read by the Hermes process, which runs
*outside* the sandbox, and `docker_forward_env: []` / `docker_env: {}` keep the container's
environment empty of it. The controls receipt records `credentials_forwarded: []` for this
reason — the model-facing tools never see the key, and `run.json` never records it.

Submissions are archived from the workspace afterwards, host-side, with `.git`, the
harness's own `rpi/` directory and the reference `executable` excluded: the binary the
agent was given back is not part of what it built. Excluding `.git` matches ProgramBench's
own submission packer, and matters for scoring: the evaluator seeds a synthetic repository
with fixed identity and fixed dates *only if the submission shipped none*, so a submission
carrying its own `.git` would make build scripts that embed a commit SHA produce a
different binary hash on every run. Evaluation is unchanged — the official
ProgramBench evaluator, in the official `task_v6` eval image.

Requirements: Docker and an x86_64 host (the images are linux/amd64 only). Without
`--cleanroom` the agent runs against a local checkout, which is useful for harness
development and is not a ProgramBench inference result.

One instance's environment can be checked on its own, without spending any agent budget:

```shell
uv run python -m automation.benchmark.cleanroom \
  --instance abishekvashok__cmatrix.5c082c6 \
  --workspace /tmp/cleanroom --receipt /tmp/cleanroom.json
```

## Upstream identity the harness adds

The cleanroom stops the agent *fetching* the upstream source. It does not stop the agent
*recalling* it, and a model that has read `abishekvashok/cmatrix` does not need to fetch
anything. So the harness adds no upstream repository identity, instance identity, commit,
or implementation-language hint of its own. Nothing agent-facing that we author carries
them:

- `TaskSpec.objective` — "Rebuild the program in this workspace from scratch…". The
  language went with the name: the submission only has to produce a `compile.sh` that
  builds an `./executable`, so the original language was never a requirement, only a hint
  about the upstream source.
- The prompt envelope every phase of every lane repeats — one `- Task:` line.
- The phase headings (`# Research:`, `# Plan:`, `# Implement:`, `# Rebuild`).
- `build_slice_record`'s `slice_id` and `title`, which `summarize_slice` renders into the
  prompt for the lanes that get harness context.
- The cell's workspace directory name, which is the agent's own cwd outside a cleanroom.
- The `--slice-id` handed to `run_agent.sh`, which it exports as
  `BOUNDROOM_SUPERVISOR_SLICE_ID`. The pinned Hermes
  path doesn't render it into a prompt, but the worker process has no use for the real name.

What they carry instead is `TaskSpec.public_id`: `task-` plus twelve hex characters of
`sha256(instance_id)`. Stable, so the same task is recognisable across lanes and repeats
in a transcript.

**Opaque in a prompt, not anonymous.** ProgramBench's instance catalogue is public and
small; anyone holding it can hash every entry and invert this in a second. It is not an
anti-memorization measure — that would need a run-scoped random or HMAC id, which would
also cost cross-run comparability. It is the harness declining to put the name in front of
the model.

`instance_id` is unchanged everywhere the agent does not read — run directories, `run.json`,
`cleanroom.json`, the scoring report, and the image name the cleanroom is built from. The
mapping stays in the receipts; it just never reaches the model.

### What the benchmark itself still supplies

This control covers what the harness adds, and stops there. The cleanroom bundles the
program's own documentation, because rebuilding from observable behaviour and docs is the
task — and for `abishekvashok__cmatrix.5c082c6` that documentation is a `README.md`
beginning "CMatrix" and linking `https://github.com/abishekvashok/cmatrix`, plus a
`cmatrix.1` man page naming the program. An agent that reads them knows what it is
rebuilding.

Sanitizing them is not on the table: it would stop this being ProgramBench's inference
environment and make it a new benchmark variant. What the preflight does instead is
**record** the other provenance signal it can see. The probe reads the image's own Git
worktree and writes any remotes into `cleanroom.json`:

```json
"git_remotes": [{"name": "remote.origin.url", "url": "https://github.com/…"}]
```

Read, never acted on — the worktree is ProgramBench's, and the harness does not edit an
environment it is administering. An empty list is a real answer, not a missing one.

## In production (CI)

`.github/workflows/effectiveness-benchmark.yml` runs the full set on `ubuntu-latest`
(native x86_64) **on manual dispatch only**:

> Nightly execution is intentionally disabled while model availability and viable phase
> budgets are being established. Run manually so every campaign has an explicit model,
> purpose, and generation.

The benchmark is an administered experiment, not a health check. The last nightly — run
36724292484 — spent 5h34m to produce nothing interpretable: nine cells each hit the 1800s
wall having written no file, then the provider stopped serving the pinned model mid-run
(`HTTP 404` from 18:27 UTC, `HTTP 403 Authorization failed` from 19:21). A cron that can
consume hours without yielding a readable effectiveness result is worse than no cron,
because its failures arrive unattributed and nobody chose to spend that time. Restore the
schedule only alongside a representative campaign design, not merely once this incident
closes. `workflow_dispatch` and every input are unchanged.

A run requires the repository secret **`NVIDIA_API_KEY`** and uploads
`effectiveness-report.json` plus the per-instance `*.eval.json` and `cleanroom.json` files as
a build artifact. Benchmark and lane runs pass `--cleanroom`. Three things are proved before
any agent budget is spent: every key in both Hermes profiles resolves against the pinned
revision's own defaults (Hermes ignores keys it does not know, and a silently ignored
`docker_network` is an agent with internet access), one trivial agent session completes and
writes where it was told to, and one instance's cleanroom materializes and fails all four
egress probes. That last check writes its receipt to `out/preflight/cleanroom.json`, so the
artifact carries it even when no cell ran.

The trivial session is stopped after 600 seconds. It runs with the profile's 18000s provider
timeouts, which are sized for a lane's longest response, and unbounded it let run 40665254421
wait 1h40m on a `z-ai/glm-5.3-flash` that never answered ("didn't respond in time on any of 3
attempts ... Connection error"). The slowest preflight that passed took 4m55s (run
36578712988), so 600s leaves twice that and turns a silent provider into a fast, logged failure.
The lanes keep their phase budgets; only this step is bounded.

An optional second secret, **`NVIDIA_API_KEY_2`**, is a rate-limit fallback. The pinned Hermes
seeds numbered siblings of `NVIDIA_API_KEY` into its credential pool by itself, so passing the
name with `--agent-env` is the whole opt-in. It answers from the first key, retries a 429 once on
the same key, and on the second consecutive 429 rotates to the next key and benches the
throttled one for an hour. It only helps if the second key carries its own quota. Before any
cell, each set key is asked once, directly, for the pinned model: a 429 there is a warning (that
key is throttled now, which the pool exists for), and anything else that is not the pinned model
answering refuses the run, because the pool would rotate to that key mid-cell. Every session
diagnosis records `credential_pool`: each key by variable name with its `last_status` and
`last_error_code`, so a key that was throttled reads `exhausted` / `429`. No key value or label is
copied.

The model id is pinned in the job environment, not read straight off `inputs.model`: the
`inputs` context is populated for `workflow_dispatch` only and an empty `model` input is
falsy, so the guard supplies the baseline id for both — and for any trigger added later. It
was written when a nightly schedule existed; the schedule is gone, but a run whose model id
resolved to the empty string is still the failure worth preventing.

That baseline id is **`z-ai/glm-5.3-flash`**. NVIDIA retired `z-ai/glm-5.3` at
2026-10-28T08:00Z: run 40663847346 failed its first preflight with `HTTP 410 Gone` ("reached
its end of life"), and the credential's catalog no longer lists it. `z-ai/glm-5.3-flash` was the
only `z-ai` id left. The pinned Hermes revision gives both ids the same 1,310,720-token context
length, and neither has a reasoning stale-timeout floor, so the profile and timeouts carry over
unchanged. The model does not: every glm-5.3 result, run 40298563694's 30.8% included, is a
different model's history. The first flash run starts a new baseline, and earlier scores,
latencies and phase durations are not comparable with it.

Dispatching with **`preflight_only`** runs the deterministic checks and stops: the config
check, the cleanroom materialization and its egress probes, and nothing that spends a model
turn - not the agent session check, not `benchmark all`, not `benchmark lanes`, not the
diagnostic probe. It is the cheap way to read what a given instance's cleanroom exposes,
including the `git_remotes` the preflight records (see
[What the benchmark itself still supplies](#what-the-benchmark-itself-still-supplies)).

The workflow is repo-specific and is not part of the reusable sync manifest.

## Reading the report

`effectiveness-report.json` holds the aggregate metrics and a per-instance breakdown.
The `score` / `all` commands also print a summary table:

```
Harness Effectiveness (ProgramBench)
  instances        : 1
  resolved         : 0 (0.0%)
  near-resolved    : 0 (0.0%)
  mean pass frac.  : 0.0%
  errors           : copy_executable_failed=1
```

## The A–E lane experiment

The benchmark above answers "how good is the harness?". The lane experiment answers the
question that actually decides what we build next: **which context-engineering strategy
makes the agent better?**

Five lanes attempt the *same* instances. Lanes differ only in how context and workflow
are treated — the model, tool authority, sandbox, workspace, agent command, total time
budget, ProgramBench evaluator and scoring code are identical across all of them.

| Lane | Treatment |
|---|---|
| **A** | One session, raw objective. No harness context, no phases. |
| **B** | The shipped harness: one bounded slice, `base.md` + `slice.md`. **Control.** |
| **C** | Fresh Research → Plan → Implement sessions, passing typed JSON artifacts. |
| **D** | C, with each artifact intentionally compacted before the next phase. |
| **E** | D, with the canonical J-Space skill administered inside each phase. |

Because each lane adds exactly one treatment to the one before it, the differences
decompose:

```text
B - A  = value of the harness's bounded context
C - B  = value of RPI
D - C  = value of intentional compaction
E - D  = value of J-Space
```

Only adjacent lanes are compared. `E - A` would measure four changes at once.

### Lane E: the canonical J-Space artifact

`E - D` is only a claim about J-Space if lane E receives J-Space itself rather than our
summary of it, so the skill text is never vendored into this repository or paraphrased in
`strategies.py`. `automation/benchmark/jspace.lock.json` pins the source repository, the
revision, the artifact path and the SHA-256 of its bytes; the operator supplies a checkout:

```shell
git clone https://github.com/Tiger3807861189/J-Space-Cognition-Suite /path/to/j-space
git -C /path/to/j-space checkout <revision-from-jspace.lock.json>
export JSPACE_ROOT=/path/to/j-space
```

At lane-E construction the harness verifies that `JSPACE_ROOT` is a Git checkout sitting
at the pinned revision and that the artifact hashes to the pinned digest, then injects
that text verbatim — binding only the two names the skill leaves open, `<skill-root>` and
`<python-command>`. The resolved identity is written into each cell's `run.json` under
`strategy.jspace` and echoed in `lane-comparison.md`, so every result states which bytes
produced it.

Resolution is fail-closed. A missing `JSPACE_ROOT`, a wrong revision, a moved artifact or
a hash mismatch skips every lane-E cell with the reason recorded in `run.json`; lane E
never silently degrades into lane D under E's name. Lanes A–D are unaffected and still run.

Verify a checkout before spending a run on it:

```shell
uv run python -c "from automation.benchmark import jspace; print(jspace.resolve().provenance())"
```

The benchmark workflow does this for itself: when a dispatch includes lane E it clones the
pin out of the lock file, exports `JSPACE_ROOT`, and fails the job if the artifact does not
resolve — so a misconfigured run stops before any agent budget is spent rather than
producing an A–D experiment labelled A–E.

Updating the pin is a deliberate act: change the revision and hash together in the lock
file, in a commit that says why. Results produced under different pins are not comparable.

### Lanes F and G: delegation (opt-in)

Two more lanes measure splitting a slice into child lanes, as SPEC-014's "The benchmark lanes"
specifies (`docs/architecture/supervised-lanes.md` in Boundroom). They run only when named, so a
run that names no lanes still runs A–E and writes exactly what it wrote before:

```shell
uv run python -m automation.benchmark lanes --run-dir out --repeats 2 --lanes B F G \
  --agent-env NVIDIA_API_KEY --agent-env NVIDIA_BASE_URL
```

| Lane | Treatment |
|---|---|
| **F** | One planning session writes a lane plan; its children run in parallel. |
| **G** | The same, with the children run one after another. |

Both start like a delegating slice under `run_lanes`. The planning session gets lane B's prompt
for the instance, the same slice with a `delegation` (4 children at most, 4 at a time), plus the
`lane_plan.planning_brief` section and a short benchmark section that says splitting is the
treatment. It hands over its plan in its handoff's `lane_plan`, and writes nothing else that
counts: whatever it leaves in the workspace is put back, as an RPI plan phase's is. The plan is
checked by the live plan checks (`lane_plan.check_plan`), with `.rpi/` as the one owned path, and
one more rule: no `revise_after`, because the benchmark runs no revision. Lane B's queue owns
`automation/`, but that is Boundroom's tree, not the program's, so a child may claim it. Children
start by `lane_plan.next_step`, so they are admitted by the pure `lane_admission` rule live lanes
start by: dependencies done, no overlapping paths, holding. Each child gets the prompt `run_lanes`
renders for a child lane.

Compare `F - B` and `G - B` against the control, and `F - G` for the effect of running the
children at once rather than in turn. F and G are never chained onto `E - D`.

**A model, not `run_lanes`.** F and G reuse the live controller's pure decisions, but they are
the benchmark's own model of child lanes. They don't import or run `run_lanes`, hold no run lock
and set no nested-run variable, so a benchmark run stays apart from live control-plane
integrations. Supervisor-controlled delegation itself is available only through `run_lanes`.
Benchmark cells still run one at a time.

**Workspaces.** Each child runs in its own workspace under the cell's directory,
`<lane>/r<repeat>/<instance>/lanes/<child_id>/workspace`, a copy of the cell's workspace as it
stood when the child started. The copy leaves out symbolic links, hard links and special files,
as every copy of an agent-written tree does, so a child doesn't see a link the cell's workspace
holds. Its session reports (controls, usage, log and, in a cleanroom, its witness receipt) go to
its own `lanes/<child_id>/agent-sessions/`, never the cell's `agent-sessions/`, and stay after the
child lands. `run.json` names them by that path in `agent_sessions` and `session_diagnoses`, and
the diagnosis judges each child's directory on its own, so F's parallel children don't mix.

**Cleanroom.** `lanes --cleanroom` runs F and G in ProgramBench's cleanroom, as lane B. The cell's
preflight and sandbox probe are lane B's. Every F and G prompt gets lane B's workspace sentence
after its rendered slice ("Workspace root is `/workspace`..."), because a relative write lands in
the container's own layer. The agent's tools reach only the workspace, so the planning session is
told to write its handoff at `/workspace/.rpi/plan-handoff.json`; the harness reads it there, never
from a file that was in the workspace before the session, and moves it to the control directory's
`plan/handoff.json`, so no child's copy of the workspace holds the whole plan. Every session, the
planning session and each child, runs under a sandbox witness of its own, held to the workspace that
session was handed, and its receipt sits beside its controls report. A child's containers mount the child's own workspace,
which is how its witness tells them apart from a sibling's. A container that mounts a running
sibling's workspace, or that a sibling's witness has already recorded, never counts for or against
it. Anything else that appears while it runs is its own to judge, including a container on the
workspace of a session that has finished. Any witness violation fails the cell as in lane B, and
the error names the session in whose workspace it happened. So does a child's workspace that its
witness couldn't hand back to the harness.

**Gates.** A child is judged on how its session ended (`agent_timeout`, `agent_exit_nonzero`),
whether every path it changed is inside its `allowed_paths` (`child_out_of_scope`), whether it
left only single-name regular files (`child_refused_entry`), whether it changed no more files
than its `max_files_changed` (`child_file_budget`), and whether its changes still land
(`lane_integration_conflict`). As live, a file the workspace's `.gitignore` ignores is no change
and doesn't land, so a build's output counts against a child unless it is ignored or inside the
child's paths. A child that passes lands in the cell's workspace and its own workspace is
removed. A child that fails fails the cell's delegation, as it fails the parent live: no new child
starts, children already running finish and are judged, and its workspace is kept and named in
`run.json`. As in lane B, handoffs aren't judged and validations aren't replayed: ProgramBench
grades what landed.

**Time.** F and G have lane B's wall-clock ceiling, `--timeout`. Planning gets the RPI plan phase's
share of it (600 of 3300 seconds). A child starting now gets what is left, divided by the rounds of
children still to start under the lane's own number of slots, and never more than the delegation's
`child_timeout_seconds`. So F's parallel children can each have the whole remainder, and F can
spend more session time than B within the same wall clock; G's children share it out one after
another, and each gets a turn. That difference is reported, not controlled.

**Measured.** ProgramBench correctness stays the primary metric. Each F or G cell's
`strategy.delegation` in `run.json` records:

- the outcome (`done`, `lane_plan_invalid`, `child_failed` or `stalled`), its reason, and the child that failed;
- whether the plan was valid, every rule it broke, and the plan itself;
- each child's verdict, budget and time;
- the children an overlap held back while a slot was free, and how many children ran at once;
- the true wall time (`wall_seconds`), the total session time (`session_seconds`, the sum that
  `wall_clock_seconds` holds for every lane), and the session time granted.

`lane-comparison.json` adds a `delegation` summary per lane, with the plan-valid rate and the
overlap hold rate, and a `true_wall_seconds` difference to each F or G comparison;
`lane-comparison.md` adds a "Delegation" section. F and G's measured wall time includes the
harness's own work between sessions (workspace copies, snapshots, landing), while lane B's is its
one session's time, so `true_wall_seconds` is a little against F and G.

An invalid plan is an outcome of the treatment, not a crash and not an unrun cell: the cell submits
what its workspace holds and stays in the comparison. ProgramBench builds a program from scratch,
so a planner has to guess paths before the code exists, and a low plan-valid rate is a finding. A
failure of the harness's own, such as a child workspace that couldn't be made (`supervisor_error`)
or children nothing could start (`stalled`), makes the cell treatment-invalid
(`harness_error`), so it leaves the deltas.

**Known limits.**

- **The sandbox probe runs once per cell.** It proves the configuration for the cell's workspace
  before the planning session. A child's configuration differs only in the workspace it binds, and
  the child's own witness checks every container the child actually gets, but a child that never
  makes a container, because its session ends before its first tool call, leaves its own mount
  unproved, as a lane B session that never calls a tool would without the probe.
- **A container is told apart by its mount.** A misconfiguration that gave one running child a
  sibling's workspace would be judged by that sibling's witness, which would find the mount sound.
  run_agent.sh binds the `--repo-root` it was given, and `run_phase` passes that from the same
  workspace it hands the runner, so such a misconfiguration needs a change there first.
- **Reusing a running sibling's container would look like no tool call.** A child whose Hermes
  attached to a sibling's container would make none of its own, and a sibling's container doesn't
  count as one already present. What stops that reuse is `docker_persist_across_processes: false`,
  which the cell's sandbox probe proves on the configuration every session gets: a probe container
  that outlives its process refuses the cell before any session starts.
- Cells from before RA-LANE-013 may record `cleanroom_unsupported`; the comparison still leaves
  them out of the plan-valid rate. No cell records it now.

Every F or G run is spending, like any other run, and needs a person's approval.

### Running it

```shell
# Small first: the default smoke instance, every lane, twice. No Docker.
uv run python -m automation.benchmark lanes --run-dir out --repeats 2 \
  --agent-env NVIDIA_API_KEY --agent-env NVIDIA_BASE_URL

# With authoritative scoring (Docker, amd64):
uv run python -m automation.benchmark lanes --run-dir out --repeats 2 --eval \
  --agent-env NVIDIA_API_KEY --agent-env NVIDIA_BASE_URL

# Score/compare a matrix that was produced elsewhere:
uv run python -m automation.benchmark compare --run-dir out --repeats 2
```

Cost scales as `lanes × repeats × instances` agent runs, and C–E use three to five agent
sessions each. Start with a few instances before spending money on the full matrix.

### Stopping when the code is good enough (`--judge`)

`--judge` makes `--repeats` a ceiling instead of a count. After each round of repeats, the
stop gate checks every cell of that round, and stops the whole experiment once all of them
pass:

1. **ProgramBench's tests** must reach `--judge-pass-fraction` (default 0.95, the
   near-resolved threshold). They are the objective score, so the gate needs `--eval`.
2. **An LLM judge** then reads the submitted source and scores it from 0 to 10, with
   `good_enough` true or false. The cell passes at `--judge-min-score` (default 7) and
   above.

```shell
# At most 5 rounds, at least 2, stopping at the first round where every lane is good enough:
uv run python -m automation.benchmark lanes --run-dir out --eval --judge \
  --repeats 5 --min-repeats 2 --agent-env NVIDIA_API_KEY --agent-env NVIDIA_BASE_URL
```

- **All lanes stop together.** Every lane keeps the same number of repeats, so the
  comparison stays balanced. Stopping a lane on its own as soon as it scored well would
  keep its lucky runs and skew its result.
- **The judge can stop a run but can't pass failing tests.** A judge is only asked once
  every cell of the round has passed the tests, so a submission that talks the judge round
  still has to pass them.
- **A judge is paid for only when it can change the decision:** not before `--min-repeats`,
  not in the last round, which stops at the ceiling anyway, and not in a round where any
  cell missed the tests, was not evaluated, or was refused by the provider. Within a round,
  it stops asking after the first cell that doesn't pass. A cell skipped because its treatment can't run (lane E without J-Space)
  doesn't hold the others back: repeating it would not change that.
- **The judge is the lanes' own agent.** It runs through the same command template, runner
  and environment, so it is Claude Code, Codex or Hermes as the lanes are. Override it with
  `--judge-agent-cmd`. `--judge-timeout` caps each session (default 600 seconds). A model
  judging code from its own runs may favour it, which is one more reason the tests come
  first.
- **The judge is blind to the lane.** It gets the task's public objective, the test result
  and the source, extracted into a fresh workspace with the archive's paths checked. Its
  slice id, workspace and environment don't name the lane or lead to the run directory, and
  its records are keyed by a random id. The prompt tells it not to build or run the code,
  and to treat everything in the submission as material, not instructions. That is an
  instruction, not a sandbox.
- **Not with `--cleanroom` yet.** There the lanes' tools run inside ProgramBench's image,
  and a judge would run on this machine while reading model-written code, so the
  combination is refused.
- **A verdict that is missing or malformed never passes,** and nor does one from a session
  that timed out or exited non-zero. The gate keeps repeating, up to the ceiling.
- **The judge's outputs are untrusted.** Its `verdict.json` and session reports are read
  and copied without following symlinks or hard links, so a judge can't have the harness record
  a file it couldn't read; a linked or oversized verdict fails as `verdict_not_a_regular_file`.
  A submission that unpacks past 256 MiB or holds more than 20,000 members is refused before
  extraction (`submission_too_large`). A lane's phase artifacts are copied the same way, and a
  `.rpi` that is itself a symlink is not copied at all. Directories nested past 64 levels are not
  descended into. Each copy writes a `refused.json` beside it (`judge/r<n>/<judge_id>/` and the
  cell directory) listing every entry it left out, with a reason (`symlink`, `hard_link`,
  `special`, `too_deep` or `unreadable`), and the error if the copy failed. A failed copy is that
  cell's error (`judge_record_unreadable` for the judge), never a pass and never a crash.
- **It needs Python 3.11.4 or later,** for `tarfile`'s `data` filter; an older Python is
  refused before anything runs.

Each round's decision is in `out/judge/r<round>/stop-gate.json`, with every cell's status
and verdict. `lane-comparison.md` adds a **Stop gate** section with the rounds run and why
the run stopped: `quality_reached`, or `ceiling`. Within a round, the cells are judged from
the lowest test score up, and judging stops at the first that doesn't pass. To re-read a
gated run with `compare`, pass the `repeats_run` from `lane-comparison.json`, or the ceiling,
as `--repeats`: `compare` rebuilds the stop-gate section from the round records, up to the
round that stopped the run.

Every judge call is an agent session and costs what one does. A benchmark run, with or
without the judge, still needs the owner's approval.

### Layout

```text
out/<lane>/r<repeat>/<instance>/submission.tar.gz   graded artefact
out/<lane>/r<repeat>/<instance>/run.json            provenance + process metrics
out/<lane>/r<repeat>/<instance>/rpi/                phase artifacts (C–E)
out/<lane>/r<repeat>/<instance>/agent-sessions/     per-session usage + controls + log + sandbox
out/<F|G>/r<repeat>/<instance>/lanes/<child>/       a child's agent-sessions/, and its workspace if it failed
out/probe/probe.json | probe/cleanroom.json | probe/agent-sessions/*.stream.jsonl
out/probe/agent-sessions/*.usage.json                 --oneshot only; capped runs read state.db instead
                                                    diagnostic only, not a cell
out/<lane>/r<repeat>/effectiveness-report.json      ProgramBench score for that cell
out/judge/r<round>/stop-gate.json                  --judge: that round's decision and verdicts
out/judge/r<round>/<random id>/verdict.json         --judge: one judge's answer, named without the lane
out/lane-comparison.json | lane-comparison.md       the comparison
```

Each `<lane>/r<repeat>` directory is exactly the shape `programbench eval` already
expects, so scoring is the same code the single-lane benchmark uses.

### What is held fixed, and why it matters

Lanes are interleaved per instance (rotated deterministically) rather than run
lane-by-lane, so provider load or time of day cannot masquerade as a lane effect.

The time budget is per *instance*, not per session: a three-session lane must not get
three times the wall clock of lane A, or it wins on budget rather than on treatment.

Within a multi-phase lane the budget is divided by fixed ceilings, not spent from one
shared remainder, and the profile is recorded in `run.json` as `phase_budgets` because it
is part of the treatment:

| phase | seconds | C | D | E |
|---|---:|:-:|:-:|:-:|
| `research` | 600 | ✓ | ✓ | ✓ |
| `research_compact` | 300 | – | ✓ | ✓ |
| `plan` | 600 | ✓ | ✓ | ✓ |
| `plan_compact` | 300 | – | ✓ | ✓ |
| `implement` | 1500 | ✓ | ✓ | ✓ |

The ceilings are written against a 3300-second lane; a different `--timeout` scales them
proportionally. Lanes A and B are one session and get the whole instance budget. C spends
2700 of the 3300 and forfeits the 600 the compaction slots cost D and E.

This profile replaced a 2700-second one after run 35715428932, where it censored the
treatments it was supposed to measure: `research` hit its 420-second ceiling in all three
multi-phase lanes, `implement` hit its 1260-second ceiling in two of three, and lane E was
killed before it wrote `compile.sh` and scored `compile_failed`. The phases that finished
peaked near 229 seconds (`plan`) and 202 seconds (compaction), so 300 leaves both room;
`research` and `implement` get about 43% more than the ceilings they kept hitting.

`plan` later took 300 seconds from `implement`, keeping the 3300 total. On GLM-5.3 no plan
session finished inside 300 seconds, scaled to 1080 at the 3.6x calibration timeout: run
38877265488 completed its first plan call at 775.8 seconds and was killed mid-work, and the
three plan sessions before it completed none. At `--timeout 11880` plan now gets 2160
seconds and implement 5400.

Two things follow, and both were bought the hard way. Implement keeps its allowance no
matter how greedy research is: run 35650966066 handed each phase the whole remainder, lane
D spent 1799 of 1800 seconds researching, and no multi-phase lane submitted anything at
all. And C does not reclaim the 720 seconds D and E spend compacting — if it did, `D - C`
would measure compaction plus whatever C did with the extra time.

More time did not fix plan, so the plan prompt got smaller. Plan failed 5 of 5 GLM-5.3
runs. Run 38877265488's one completed plan call took 775.8 seconds, and 6676 of its 7532
output tokens were reasoning. Run 39452756957 completed no call in its 2160 seconds and was
still "receiving stream response" at 2112. Research's first call comes back in 10 to 19
seconds. The difference is that plan's prompt inlined research's whole artifact, about 6 to
8k characters. The pinned Hermes has no per-session cap on output or reasoning that reaches
the nvidia provider: `--oneshot` builds its agent without `max_tokens`, the nvidia profile
always sends its own 16384, and that profile puts no reasoning field on the wire, so
`--reasoning` changes nothing there. So plan now gets a path instead of the artifact:
`.rpi/research.json`, or `.rpi/research.compact.json` in D and E when compaction landed.
The artifact is already in the workspace and plan reads it with its file tool. `run.json`
records this per RPI cell as `plan_research_handoff`. **Plan results from before this
change are not comparable with results after it.** The earlier ones gave plan the research
inline, the new ones make plan read it. No real run has yet shown that this lets plan
finish.

Implement then showed the same stall. In run 40298563694 its first call completed at
1000.5 seconds, with the plan's 4885 characters inlined in a 7379-character prompt. In that
same run plan, which reads research by path, answered its first call at 8.2 seconds. So
implement now gets a path too: `.rpi/plan.json`, or `.rpi/plan.compact.json` in D and E
when compaction landed. `run.json` records this per RPI cell as `implement_plan_handoff`.
**Implement results from before this change are not comparable with results after it.**

A session that runs the budget out is asked to stop (SIGTERM), given five seconds to flush
and exit, and then killed with its tool subprocesses (SIGKILL). The phase is recorded with
returncode 124 — the same code `timeout(1)` reports — and the grace is recorded separately
as `grace_seconds`, never charged to the phase. The cell counts as a failure and the matrix
continues; one slow cell does not take the finished lanes with it. Repeated 124s mean the
budget is too small for the instance, not that the lane lost.

A session killed at its ceiling archives a **0-byte log**, and no buffering setting
changes that. Under `--oneshot` Hermes redirects the turn's stdout *and* stderr to
`/dev/null` for the whole call tree and prints the final response only after the turn
returns, and it disables logging, so `$HERMES_HOME/logs/agent.log` holds nothing past
startup either. Runs 35715428932, 35736569601 and 35788842735 all recorded this;
`PYTHONUNBUFFERED=1` stayed in the Hermes branch of `run_agent.sh` only because it is
harmless. Where the evidence actually comes from is the diagnostic transport below.

### The diagnostic transport (`stream-json`)

`BOUNDROOM_HERMES_TRANSPORT=stream-json` runs the session as
`hermes chat -q "$PROMPT" --format stream-json` instead of `hermes --oneshot "$PROMPT"`.
That path flushes one JSON object per event — `system/init`, text deltas, `tool_use`,
`tool_result` — so a session killed at its ceiling keeps everything it had already emitted.
The raw JSONL is archived untouched as `agent-sessions/<stem>.stream.jsonl`, with the
ordinary controls receipt beside it and `transport` recorded in it.

**This is a diagnostic, never a lane.** `hermes chat` is a different execution path inside
the agent, so a result produced on it is not comparable with an A–E cell measured on
`--oneshot`, and it carries no `--usage-file` receipt — that flag has no effect outside
`-z/--oneshot`, so the probe records no usage rather than an empty one that would read like
a session that spent nothing. What accounting the transport does give is the terminal
`result` event — exit code, wall duration and token counts — recorded as
`stream.terminal_result`. That event names no model, and `system/init` reported `model: ""`,
which was not a gap in the protocol but the symptom of a dropped pin: `HERMES_INFERENCE_MODEL`
is read only on `-z/--oneshot` and the TUI, so a chat session resolved
`model or config.model.default or ""` and fell through to Hermes' own default. The launcher
now passes `--model` and `--provider` on this transport, and the served model is read from the
ledger and compared — see [First-turn accounting](#first-turn-accounting---max-turns). The
default transport stays `oneshot`; an unrecognised value is refused with exit 64 rather than
silently falling back.

```shell
uv run python -m automation.benchmark.probe \
  --instance abishekvashok__cmatrix.5c082c6 --out-dir out/probe \
  --agent-env NVIDIA_API_KEY --agent-env NVIDIA_BASE_URL
```

The probe reaches the same agent through the same shell as a lane, so it inherits the same
audited set of launcher variables and takes the rest one name at a time through the same
`--agent-env` resolver — a diagnostic does not get to hand an agent what a lane may not.
Being a diagnostic is why it needs the flag at all: with nothing selected it reaches the
provider unauthenticated.

It also runs **where a cell runs**. The probe materializes the same
`task_cleanroom_v6` workspace through `prepare()`, names the image in
`BOUNDROOM_HERMES_SANDBOX_IMAGE`, runs the same `--sandbox-probe` proof of both
backends before it spends any budget, and wraps the session in the same `SandboxWitness`,
down to the exact-id cleanup on a timeout kill. Its workspace directory is named from
`public_id`, like a cell's, because the agent's shell prompt shows its own working
directory. The receipts land in `out/probe/cleanroom.json` and in the record's `cleanroom`
and `sandbox` keys. Without this the probe answered about a bare `git init` directory on
Hermes' local backend with no reference `./executable`, no bundled docs and no
`NetworkMode=none` — the environment PRs #55 and #56 retired — and a 600-second answer
about the wrong sandbox is worse than none.

Witness findings are **recorded, not raised**, which is the one place the probe departs
from a cell. A cell refuses on a violation because a violated sandbox makes its score not a
ProgramBench result; a probe has no score, and its timeline is the whole deliverable, so
discarding it over a finding about the environment would lose the finding too. The pre-turn
`--sandbox-probe` proof still refuses outright — that one costs nothing to repeat.
`--no-cleanroom` restores the old synthetic path for exercising the module without Docker;
its summary says `NO CLEANROOM` and its timings are not comparable to a lane's.

Unlike `--oneshot`, which sets `HERMES_YOLO_MODE=1` inside Hermes, the `chat -q` path takes
the unattended approval route, where `approvals.single_query_mode` defaults to `deny` and
`execute_code` answers `BLOCKED`. The launcher exports `HERMES_YOLO_MODE=1` for this
transport only, before the process starts — `tools/approval.py` freezes the value at import,
so a later assignment would not take — which removes that one avoidable difference. It does
not make the two transports identical. Catastrophic commands still stop at the hardline
floor, which runs ahead of the override, and the session is in a network-none disposable
container either way.

### First-turn accounting (`--max-turns`)

The transport above ruled execution latency out and cannot rule anything else in. Hermes'
stream-json emitter carries `system/init`, text deltas, `tool_use`, `tool_result` and the
terminal `result` and nothing else — its own `on_tool_progress` says reasoning progress is
not part of the protocol — and a reasoning model emits no text until it has finished
reasoning. So a phase that reasons through its whole ceiling and is killed before its first
visible token records exactly one event, which looks identical to a provider that never
answered. Run 36679174467 recorded that shape: init at ~6s, 599 seconds of silence, no tool
call, no artifact.

That run's **duration is not GLM-5.3 evidence**, and neither is any other stream-json timing
taken before the pin was passed as a flag. Its `probe.json` records `controls.model:
z-ai/glm-5.3` — the request — and `usage: null`, because the ledger read did not exist yet, so
which model spent those 599 seconds cannot be recovered. The shape of the failure is still the
reason this section exists; the number is not a latency measurement of the pinned model. What
remains GLM-5.3 evidence is everything measured on `--oneshot`, which honours the pin: lane A's
7–16 minute spacing between tool calls in run 36578712988, that run's 4m55s preflight, and the
nine 1800-second cells of run 36724292484.

`reasoning_tokens` is what separates the two, and no single Hermes path hands over both the
cap and the count:

| | `--oneshot` (what a lane runs) | `chat -q --format stream-json` |
| --- | --- | --- |
| Turn cap | **ignored entirely** | `--max-turns`, consumed |
| `--usage-file` report | written on every exit path | not written |
| `reasoning_tokens` | in the report | in `state.db:session_model_usage` |

So the cap goes on the transport that consumes it, and the accounting is read from Hermes'
own session ledger.

```shell
uv run python -m automation.benchmark.probe \
  --instance abishekvashok__cmatrix.5c082c6 --out-dir out/probe \
  --transport stream-json --max-turns 1 --budget 1800 \
  --agent-env NVIDIA_API_KEY --agent-env NVIDIA_BASE_URL
```

**The pinned `--oneshot` path honours no turn cap at all**, so asking for one there is
refused rather than recorded. `hermes_cli/oneshot.py` constructs its `AIAgent` without
passing `max_iterations`, which leaves `run_agent.py`'s default of `sys.maxsize`; and all
three ways to set it — the `--max-turns` flag, `agent.max_turns` in `config.yaml`, and
`HERMES_MAX_ITERATIONS` — are read in `cli_init_mixin._init_turn_limits` on the chat path
that `--oneshot` bypasses ("Bypasses cli.py entirely"). A receipt reading `max_turns: 1` over
a session that ran to the wall clock is a mislabelled measurement, which is worse than none,
so both the launcher (exit 64) and the probe (`ValueError`) refuse the combination. On the
chat path the cap is passed as the flag, never written into `hermes-benchmark.yaml`, because
that file is the posture every A–E lane shares and a lane must not be capped at one turn.

Because the capped path writes no `--usage-file` report, the accounting comes from
`session_model_usage` in `$HERMES_HOME/state.db`, keyed on the session id the stream's own
`system/init` names. That table is written through `update_token_counts`, the chokepoint every
per-API-call delta flows through on every path, so a `chat -q` session lands there even
though the report does not. It is opened read-only, by URI: the harness is reading evidence
out of somebody else's database, not administering it. A fallback mid-session leaves a second
row; the counters are summed, the busiest route is named, and `routes` travels with them so a
blend is never read as one model's numbers. What the ledger does not carry is
`turn_exit_reason` — on this transport the stream's terminal `result` is what says how the
session ended.

#### The served model is compared to the requested one

`controls.json` records what the harness **asked for**; the ledger row records what was
**billed**. Run 36822804022 asked for `z-ai/glm-5.3` on the capped transport, was served
`nvidia/nemotron-3-ultra-550b-a55b` with `routes: 1`, and reported success — so a receipt whose
every number described a model nobody chose passed a green check. The oneshot preflight had
compared served against asked since it was written; the stream-json checkpoints had not.

Three conditions now hold before any capped measurement is reported, in
`probe.attribution_error` so that a manual invocation cannot bypass the CI step that calls the
same function:

- the ledger's `model` equals `HERMES_INFERENCE_MODEL`;
- the ledger's `provider` equals `HERMES_INFERENCE_PROVIDER`;
- `routes` is 1 — the busiest route names the model, so a blend can satisfy the request on its
  face while summing a second model's counters into it.

The verdict is recorded as `attribution` in `probe.json` rather than raised on, for the same
reason the sandbox observation is: the receipt is the deliverable and a mis-served model is a
finding about it. It prints as `attribution WRONG MODEL: …`, and `python -m
automation.benchmark.probe` exits **1**, so the evidence survives and nothing reports a
measurement of a model it did not measure. A session that never reached an API call leaves no
row and no verdict — that is a finding about the session, not a mis-served model. The pin is
sent as a flag and never written into `hermes-benchmark.yaml`: that file is the runtime posture
every lane shares, and `-f model=…` has to stay the experiment's control. At the pinned
revision `DEFAULT_CONFIG["model"]` is a bare scalar, so a `model.default` key would also have
to be taught to the recursive config verifier, for a seam the chat CLI already exposes.

What the lineage therefore holds:

| run | path | served | reading |
| --- | --- | --- | --- |
| 36679174467 | stream-json research | unrecoverable | not GLM-5.3 latency evidence |
| 36822804022 | oneshot preflight | `z-ai/glm-5.3` / `nvidia` | GLM-5.3 access proven |
| 36822804022 | stream-json cap + research | `nvidia/nemotron-3-ultra-550b-a55b` | accounting machinery proven, model treatment invalid |

Whichever source was used is recorded as `usage_source` and printed, next to
`elapsed_seconds` and a seconds-per-api-call line, because the finding is a ratio: ten
minutes spent emitting a large hidden reasoning trace and ten minutes spent waiting to start
a small one are the same wall clock. No accounting at all prints as `NO USAGE REPORT` rather
than being omitted — silence there would read as a turn that cost nothing.

Both mechanisms are proved before a probe run spends anything on them, in a CI step that
takes about a minute. It drives a prompt needing three sequential tool calls under
`--max-turns 1`: uncapped that is four or more API calls and two files, and capped it is the
one turn plus the single toolless summary call Hermes makes on the way out
(`agent/turn_finalizer.py:157`), with the third step never reached. So `api_calls <= 2` and a
missing second file are the cap being consumed rather than the model being brief, and a
ledger row carrying non-zero input and output tokens is the accounting source still being
where the probe reads it. The same step runs the attribution comparison above, before it reads
the cap at all: an `api_calls` count from a model nobody asked for is not a weaker measurement
of the cap, it is a measurement of something else. Both have a silent failure mode worth a minute: a cap the transport
ignores produces a confident mislabel, and an accounting source that moved produces zero
tokens, which reads exactly like a stalled provider. The step is gated on the probe input, so
an A–E dispatch is untouched.

One research phase at the lane's own 600-second ceiling. `out/probe/probe.json` holds the
phase result, the artifact and its schema errors, the tool-event timeline with offsets from
the first event, the terminal `result` accounting, the cleanroom and sandbox receipts, and
every event naming `research.json` at the offset of the event that named it; the printed
summary answers what
the model did first, whether it ever called a tool to write the artifact, when, and what the
tool said back. In CI it is the `probe` input on the workflow, which reuses the same Hermes
install and config-verification preflight and skips the matrix and eval entirely.

`out/probe/probe.json` and `out/probe/rpi/` are the probe's own outputs under the same
ownership rule as a phase artifact directory: it creates them or it refuses. A run directory
that already holds either is left byte-for-byte alone and the probe stops before spending the
phase budget, so a second probe into a directory that already answered the question cannot
destroy the answer it was run to re-check.

Symlinks in the agent's `.rpi` are **skipped, not followed** - including a `.rpi` that is
itself a symlink, which is checked before the directory is read at all. `Path.is_dir()`
follows links, so gating only on it and then filtering entries leaves the container
unguarded: every entry of the link target arrives as a real file and no per-entry check ever
sees a link. Entries that are not regular files are skipped too, which is the same rule and
also stops a directory in `.rpi` from aborting the copy and taking the already-collected
artifacts with it.

Hard links are skipped by the same predicate. A hard link is not a symlink and `is_file()`
is true for it, so neither existing check saw one: the host's bytes were copied out and
listed under `rpi.copied` as though the session had written them. It grants no read
authority the agent lacks - `HOME` is inherited either way - so what it cost was the
evidence, which claimed a clean collection of something the session never produced.

Each skip is named in `probe.json` under `rpi.skipped_links`, `rpi.skipped_non_files` and
`rpi.container_skipped`, and printed in the summary. The probe collects what a session
produced; dereferencing a link the session left would hand an evidence collector read
authority over the whole host filesystem, which is not what it is for. Skipping rather than
refusing keeps a session from halting its own diagnostic by leaving a link or a directory,
and naming the skip keeps it from reading as "the agent wrote nothing".

### Session diagnosis, and probing plan

Runs `37775851881` and `38248084765` lost lane C's plan phase the same way. Plan was killed at its
1080s ceiling with no `plan.json`, a 0-byte log and no usage report. The lane-wide witness held one
container, created at 12:21:57Z, which was during research, 35 minutes before plan launched at
12:56:44Z. Plan's `.sandbox.json` was a byte-for-byte copy of research's. Nothing the lane kept could
say whether Hermes reached the model, whether the model answered, or whether a tool ran.

Every cell's `run.json` now carries `session_diagnoses`, built by `automation/benchmark/diagnosis.py`.
It only reads what each session already left behind, so it adds no model call and changes no prompt,
budget, flag or transport. For each session it records the following:

- **Phase and pid.** It matches the session to its phase through the `:phase` suffix of the slice id,
  not through ordering. The pid comes from the stem.
- **One clock.** All times are offsets from launch: `turn_started`, `first_stream_event`,
  `first_completed_model_call`, `last_completed_model_call`, `first_model_output`, `first_tool_call`,
  `first_tool_result`, `last_activity` and `first_container`. Termination comes from the phase
  result: return code, offset, whether the budget killed it, and whether the artifact was valid.
- **Its own containers only.** These are the witness's containers whose `created_at` falls inside
  the session's launch-to-termination window. Containers from other sessions are counted but not
  credited.
- **`missing_evidence`.** Every absent source is named, with the reason when the transport explains
  it. Examples: a 0-byte `--oneshot` log, no usage report, an empty stream, a `HERMES_HOME` that is
  gone or never got a `state.db`.
- **A `verdict`.** This is the furthest stage the evidence proves the session reached. The values
  are `no_turn_start_recorded`, `no_completed_model_call`, `no_tool_call_recorded`,
  `tool_call_without_recorded_result`, `active_until_budget`, `exited_without_artifact`, `completed`, and
  `evidence_unavailable` when there is neither a ledger nor a stream.
- **`last_persisted_activity`.** This is the session row's `last_activity_description`, its
  provenance and its offset, plus a `state` read from the description and the `source` it came from:
  - `receiving_chunks`: chunks were arriving;
  - `awaiting_first_chunk`: the stream attempt had no chunk yet;
  - `silent_after_chunks`: chunks had arrived, then stopped;
  - `reconnecting`: a stale-stream kill, a stream retry, or "no output from provider ... reconnecting";
  - `retry_backoff`: waiting between attempts (retry, error, empty-response or auto-recovery
    backoff, API error recovery, "retrying in Ns");
  - `non_streaming`: waiting on, or killing, a non-streaming call;
  - `other`: any other description;
  - `cleared`: the description is `''`. Hermes clears it when the turn exits, including the exit a
    SIGTERM causes, and a blank wait notice writes `''` too;
  - `never_persisted`: the description is NULL, so none was ever saved;
  - `unavailable`: there is no session row, or the store has no such column.

  Hermes clears the label when it handles the budget kill's SIGTERM. So just before signalling, the
  adapter takes a read-only snapshot of the session row, with a 0.5s timeout, into
  `<stem>.activity.json`. The diagnosis prefers it (`source: pre_sigterm_snapshot`) over the row
  left after exit (`state_db_after_exit`). A failed snapshot, or a budget kill without one, is named
  in `missing_evidence`. The snapshot never raises into the kill.

  Hermes persists the description at most once every 60s, overwrites it, and truncates it to 120
  characters, so the field is one late sample, never a history. "waiting for stream response (Ns,
  no chunks yet)" counts as `other`. Despite its wording, Hermes writes it whenever it has been under
  60s since the last chunk or since the stream opened, so it can't tell you whether a chunk ever
  arrived. An older `state.db` without the column is named in `missing_evidence`.

The source that makes this work on `--oneshot` is Hermes' own `state.db` in the session's throwaway
`HERMES_HOME`. It is read read-only, and message content is never copied. At the pinned revision
Hermes writes three things while the turn runs, so a budget kill leaves them on disk:

- the `sessions` row at turn start, before the first model call (`agent/turn_context.py`,
  `_ensure_session_row`);
- a `session_model_usage` update for each completed call, with `first_seen` and `last_seen`;
- `messages` rows after each tool result (`agent/tool_executor.py`).

**Limits.** No source available here can tell a provider that never answered apart from a model
reasoning through one unfinished call. The usage row is written only when a call completes, and
neither transport reports reasoning in progress. `no_completed_model_call` says exactly that rather
than choosing one. Individual provider requests are not observable either: only completed calls
are. Hermes opens its store best-effort, so a missing `state.db` leans towards a session that never
reached the turn, but a store that failed to open looks the same. That case is reported as
`evidence_unavailable`. Two more verdicts name what was recorded, not what happened. An empty
ledger is `no_turn_start_recorded`, because Hermes logs and swallows a failed turn-start write. No
recorded tool call is `no_tool_call_recorded`, because a tool call is persisted only after the tool
makes progress. The ledger lives on the runner and is read there,
in the same job. Records from earlier runs cannot be re-diagnosed from the uploaded artifacts:
running it over run `38248084765`'s download gives `evidence_unavailable` for both sessions,
correctly. It also attributes research's one container to research and none to plan.

The probe can now administer plan: `--phase plan --research-artifact PATH`. The research file is held
to the schema the lane holds it to, since an invalid one stops a lane before plan. It is seeded at
`.rpi/research.json` without being altered and recorded by sha256 under `research_input`. The prompt
is the one `plan_prompt()` composes for the lane. In CI, `probe_phase: plan` first runs research
exactly as lane C does, on `--oneshot` at research's share of `timeout`. It then probes plan over
`stream-json` on that research. Only plan's transport differs from the lane, and the plan probe's
`probe.json` carries the same `diagnosis` a cell gets.

### The phase artifact contract

A phase that owes the next one a typed artifact must write it *as a checkpoint*, not as a
hand-in. The prompt asks for `research.json` / `plan.json` to be created immediately,
schema-valid, and updated as work proceeds, because the session can be stopped at any
moment and whatever is in the file then is what the phase produced.

Asking for that was not enough on its own. In run `37420620542` the research phase ran
uncapped for its whole 1800-second ceiling and wrote `research.json` **once**, 116 seconds
in, on its fourth model response; it then made 21 more tool calls without writing again,
and the reference binary's flag surface, exit codes and terminfo dependency that those calls
established died with the transcript. The artifact was schema-valid and 971 characters, with
`unknowns`, `risks` and `evidence` all empty. "Update it as you work" was already in the
prompt, so what was missing was the cadence rather than the intent. The research prompt now
carries a **checkpoint protocol**: write the artifact as the first tool action before any
investigative command, update it before issuing another investigative call whenever a result
changes a finding, and never make more than three investigative tool calls without writing
again - plus a checkpoint before any command that may block and after a failure that changes
what is known. It is kept out of implement: the same three-call bound there would interrupt
every third edit to rewrite a summary.

`RESEARCH_SPEC` was deliberately left alone. Requiring non-empty `findings` or `evidence`
would reject that stub but not the staleness behind it, since one superficial finding would
pass while twenty minutes of discoveries stayed unbanked. Schema validity and checkpoint
freshness are different contracts, and only the second one was broken.

Plan later failed the same way, and now carries the same protocol. Run `39556002331` (main
`5abf2b4`, after plan began reading `research.json` by path) completed its first model call at
12.6 seconds and made 8 tool calls with 29652 reasoning tokens. Its last call came at 1747.6
seconds, and it was still streaming when its 2160-second budget killed it. `plan.json` was still
the empty initial checkpoint: `goal` empty and every list empty. It was rejected with `missing or
empty text field: goal`, so implement never ran. The plan prompt now has a checkpoint protocol
modelled on research's. Read the research, then write a non-empty `goal` and rough
`implementation_steps` before any further exploration or deliberation. Rewrite the whole file
whenever a step, file, validation, risk or reference changes, and never make more than three tool
calls without writing again. It shares research's rules about blocking commands and chat output
word for word, and research's rendered prompt is unchanged byte for byte. Plan results from before
this change are not comparable with plan results after it. Whether the protocol holds under a real
plan session is unproven until a run administers it. `PLAN_SPEC` is unchanged, for the
same reason `RESEARCH_SPEC` is.

Implement then failed the same way, one phase later. Run `39638802502` (main `443f207`) was the
first valid lane C treatment: research and plan both banked schema-valid artifacts, so implement
ran for the first time. It completed 26 model calls, the first at 68 seconds and the last at
2699.7, then streamed for about 45 minutes without completing until its 5400-second budget killed
it. It left four probe scripts under `tests/` and no source and no `compile.sh`, so all 769 tests
were `not_run` on `compile_failed`. Implement owes no typed artifact; its durable state is the
build. The RPI implement prompt (lanes C/D/E) now ends with a **build-first protocol**: before any
probe script or deeper exploration, create a workspace-root `compile.sh` that builds a stub
`./executable` and see it succeed, then grow the program in small steps, rebuild after each
meaningful change, never make more than three tool calls without a successful rebuild, and make
sure the build works before anything slow or blocking. Paths are absolute under the sandbox, as artifact paths are. Lanes
A and B are single-session controls whose prompts define their treatment, so they do not get the
protocol, which means A/B and C/D/E now differ in this instruction as well as in their phases.
Research, plan, compaction and lane A prompts are unchanged byte for byte. Implement results from
before this change are not comparable with implement results after it.

The protocol did not survive a kill. Run `40399303297`'s implement phase completed its last
model call at 3287 seconds, streamed for about 35 minutes, and was killed at its 5400-second
budget with `cmatrix.c` half-edited: an identifier used before it was declared and a syntax error
at line 397, and the cell was scored `compile_failed`. Whether that session ever had a building
tree is unknown, because no tool transcript survived, but a kill mid-edit discards one if it did. The
harness cannot see the agent's builds, because `--oneshot` leaves no tool transcript, and
compiling host-side would test a toolchain the grader does not use. So the record is taken
inside the build. Before implement, the harness writes `.rpi/build.sh`. It runs `compile.sh` in
the agent's own environment and, only when that exits 0, writes a tarball of exactly what the
submission would contain to `.rpi/last-build.tar`, via a temp file and `mv` so a kill
mid-write keeps the previous record. The build-first protocol names that script as the build
command and says a stopped session is graded on the last recorded build. When implement is
killed at its budget, the harness swaps the workspace's submittable contents for that record
before the submission is archived. `.git`, `.rpi` and the reference `executable` are never
swapped, because they are never submitted. The record is checked before anything is removed:
it is written from inside the sandbox, so it is extracted with tarfile's `data` filter into a
staging directory first. An implement that ends on its own is graded as it left the
workspace. Each RPI result records what happened as `implement_restore`:
`{"restored": true, "entries": [...]}`, a reason when nothing could be restored, or null
when implement was not killed. Lanes A and B have no build-first protocol and are never
restored. Implement results from before this change are not comparable with those after it.

Research, meanwhile, never ended on its own. In run `40298563694` it made 42 calls and was still
streaming when its 2160-second budget killed it, with a valid 9397-character artifact already
banked. Plan, in the same run, finished unprompted in 269 seconds. Research's prompt said what to
gather and how to bank it but never when to stop, so it now ends with a **stop rule**: research is
done when the artifact records the observable contract and each remaining unknown is recorded as
one, and once further commands would only confirm or polish what it already says, research writes
it one last time and ends. Ceilings stay fixed, so an early finish saves wall clock and provider
calls; it does not give implement more time. Only research prompts carry the rule (lanes C/D/E and
the research probe), and the rest of research's prompt is unchanged byte for byte. Research results
from before this change are not comparable with research results after it.

Plan then started doing implement's job. In nemotron-3-ultra runs `40784747377` and `41021760018`,
plan ran 1790 and 1696 seconds and both times wrote the whole program: source, `compile.sh`, and a
build over the reference `executable`. Its prompt said "Do **not** implement it". Implement
inherited a finished program and only re-verified it, so lane C read `administered: valid` while
measuring something closer to Research, then Plan and Implement merged, then Verify. Two changes
followed. First, every phase that owes only an artifact (research, plan and both compactions) has
its workspace **put back**. Before the session, the harness archives the workspace, less `.git`
and `.rpi`, to the cell's control directory outside the mount. Afterwards, any path the session
added, removed or modified is restored from that archive, the reference `executable` included,
before the next phase starts. Each phase result records those paths as `discarded`. It is empty
when the phase wrote only its artifact, and non-empty means the session did work its phase does
not own. Second, plan's prompt now ends with a **stop rule** like research's. It may write only
`plan.json`, anything else is put back, and the plan is done when it names every file, the
order, and how each step will be checked; running those checks belongs to implement. The rest
of plan's prompt is unchanged byte for byte. Plan and implement results from before this change
are not comparable with those after it.

The first run with the put-back, `41177348090`, crashed before research began. `docker cp` keeps
the image's mode bits, and the reference `executable` ships as `---x--x--x`: the runner owns it
but cannot open it. The agent runs as root, which ignores the missing read bit, so nothing had
read the binary host-side before. The archive now grants owner read only while it is written,
and the put-back restores every path's held mode, so the binary goes back as `0111` with its
original bytes. The put-back also no longer assumes `.rpi` exists: a phase that writes no
artifact may never create it.

The protocol held - and uncovered a path bug underneath it. Run `37440878348` administered
it against the same instance, model, transport and 1800-second ceiling: the artifact was
written as the **first** tool action at 4.8 seconds and updated **eight** times, with at most
four investigative calls between the first seven writes. It then stopped: the session spent
its last 927 seconds probing the reference binary through a pseudo-terminal and banked none
of it, so the cadence holds under ordinary exploration and lapses once the model locks onto
one hard sub-problem. One of the eight checkpoints was schema-invalid for 24.7 seconds
(`"relevant_files": "see files"`), which a kill inside that window would have turned into a
void lane.

None of the eight were collected. Every write reported `verified` with a growing byte count,
and every one resolved to `<host workspace>/.rpi/research.json`, which inside the container
is not the bind mount but an empty directory in the container's own writable layer: the bytes
died with the container and the phase read as artifact-absent. Hermes remaps the terminal
tool's working directory to the sandbox's `/workspace`, while the file tool resolves a
relative path against `TERMINAL_CWD` - the host path. In the same session, seconds apart,
`terminal` running `pwd` answered `/workspace` and `write_file` given `.rpi/research.json`
answered `/tmp/pb-probe-task-.../.rpi/research.json`. The harness had handed out a filename
whose meaning differed between the model's own two tool families.

The trap was latent until the checkpoint protocol reached it. Before the protocol the model
explored first - `pwd && ls -la /workspace` - and wrote the absolute path it had just seen,
which is why run `37420620542`'s single stale artifact was nevertheless collected. "First
tool action, before any investigative command" removed the step that taught it the path.

So the harness now names the path instead of leaving it to be inferred.
`ExecutionContext.agent_workspace` is the agent's own view of the workspace root -
`/workspace` under the cleanroom, empty for local execution, where the agent stands in the
workspace and nothing needs translating - and `artifact_path()` is the one place that turns
it into the string a prompt shows. Every RPI-writing phase goes through it, not just
research: `plan.json` and both compaction outputs carried the same ambiguity and would have
failed the same way one phase later. `read_artifact()` stays host-side: the absolute path and
the host workspace are two views of one bind mount, and collection must outlive the
container.

`compile.sh` and the sources the implement phase writes have the same two meanings and no
harness-chosen path to hand over, so the sandbox root is stated instead, by
`workspace_instruction()` - one sentence, one helper, **all five lanes**. This is a fact
about the ProgramBench environment rather than a context treatment, and a lane that had to
infer where the graded files go would make its comparison partly a measure of that
inference: if only the envelope lanes knew, `B - A` would stop being the harness's bounded
context. A, C, D and E receive it in the immutable envelope. B's prompt is the shipped
`base.md`/`slice.md` rendering and never sees the envelope, so `SliceContextStrategy`
appends the same sentence after the rendered prompt. Not inside the bundle: the renderer
prints the bundle twice - as the execution-constraints list and again inside the compact
context JSON - so a sentence placed there reached B twice while every other lane got it
once, and extra salience for a fact meant to be held constant is itself a difference
between lanes. B's bundle therefore stays byte-for-byte the shipped one, and the generic
`base.md`/`slice.md` are not edited to carry a benchmark environment fact.

So the two contracts are layered: every lane is told the model-visible workspace root,
exactly once, and the RPI lanes are additionally told the absolute path of each artifact
they owe the next phase.

If a required artifact is absent or schema-invalid, the lane **stops**. It does not
fabricate the handoff: the harness used to substitute a stub (`"research phase produced no
artifact"`), which is how six multi-phase cells across two runs came to be scored on a
treatment they never administered. Each phase therefore records its own state, keeping
administration apart from validity:

| state | what it means |
|---|---|
| `completed` | exit 0, and any required artifact arrived schema-valid |
| `censored` | killed at its ceiling (124), but the required artifact was there — a legitimate outcome |
| `treatment_invalid` | a required artifact was missing or schema-invalid — the treatment was not administered |
| `failed` | some other non-zero exit |

Phase artifacts live in `<workspace>/.rpi/` and are excluded from the submission archive,
so what ProgramBench grades is the same kind of thing in every lane. They are copied out to
`out/<lane>/<repeat>/<instance>/rpi/`, and that copy **creates** the directory rather than
replacing it: if one already exists the run stops with

```text
refusing to overwrite pre-existing phase artifact directory: out/.../rpi
```

`submission.tar.gz` and `submission.files.txt` follow the same rule and stop the same way:

```text
refusing to overwrite pre-existing submission output: out/.../submission.tar.gz
```

Both paths are claimed before either is written, so a refused re-run leaves neither a stray
submission nor a half-written manifest.

Re-running into a populated run directory used to delete what was there first — the evidence
of the attempt under investigation, destroyed by the attempt investigating it. Point
`--run-dir` somewhere new, or move the old output aside deliberately. A write that fails
part-way removes only what that call created, never what it found.

### Reading the comparison

`lane-comparison.md` reports four groups. **The primary metric is ProgramBench
correctness.** A lane that saves context but loses resolve rate is worse.

- **primary** — resolve rate, near-resolve rate, mean pass fraction
- **measurement** — branch-balanced pass fraction, executions, unique tests, censored phases,
  phases that produced no artifact
- **efficiency** — wall clock, agent invocations
- **process** — phase failures, non-zero exits, compression ratios
- **stability** — standard deviation across repeats

### Pooled score, branch-balanced check

`mean_pass_fraction` is ProgramBench's own score — passed over *executions*, pooled across
test branches — and stays the primary outcome. The denominator is not constant across
lanes: the suite runs once per test branch, and how many executions a branch contributes
depends on the submission. In run 35715428932 the same 769 test names produced 769
executions in lane E and 1649 in lane D.

So each lane also reports `branch_macro_pass_fraction`, the same results with every branch
weighted equally, plus `executions` and `unique_tests`. It is a sensitivity check, never
the score. On that run the pooled figures read A 83.3%, B 77.7%, C 76.7%, D 73.3% while
the balanced ones read A 84.2%, B 83.0%, C 75.4%, D 77.9% — B and D swap. A pooled delta
smaller than the gap between the two is a weighting artefact, not a treatment effect.

### Provider validity

A score only means something if the provider answered. Every cell is classified in
`run.json` as `provider_validity`, and a lane takes its worst cell:

| verdict | what happened |
|---|---|
| `valid` | every session was served, or ended for an experiment-local reason (its phase ceiling, a bad submission) |
| `provider_degraded` | some session was served and another was refused |
| `provider_unavailable` | nothing was ever served and the provider is on record refusing |

A non-valid lane keeps its score as a *diagnostic* and is dropped from the deltas: both
sides of a subtraction have to be outcomes the provider produced. Run 35701448042 is the
case — NVIDIA rate-limited every attempt in lanes A, B, D and most of E, and the report
rendered that as `D - C = -74.8% mean pass`.

The verdict needs the provider on record, in the session's own log:

```text
❌ Rate limited after 3 retries — HTTP 429 ...   → rate_limit
❌ API failed after 3 retries — Connection error  → unavailable
```

A missing usage report is **not** evidence. A session killed at its phase ceiling writes
none either, and returncode 124 stays an experiment outcome. The matched line is copied
into `run.json`, and the logs themselves are uploaded with the report, so a verdict can be
checked against the output that produced it.

### Treatment validity

A second, independent question about the same cell: the provider answered, but did the lane
administer the treatment its name claims? `run.json` records `treatment_validity`, and a
lane is `invalid` if any cell is.

A cell is invalid when a required phase artifact never arrived — including a compaction
artifact, since a D cell whose compaction did not land is lane C wearing D's name. Like a
refused cell, it keeps its score as a *diagnostic* and is dropped from `C - B`, `D - C` and
`E - D`; `run.json` names the reason (`required_phase_artifact_missing`) and the phase.

Being censored is not being invalid. A phase killed at its ceiling that checkpointed its
artifact ran its treatment and ran out of road, and stays in the comparison.

One repeat per cell is too noisy to interpret; use at least two while developing the
instrumentation and at least three before believing a result.

### Known limits

- **ProgramBench is greenfield.** The workspace holds a compiled reference and its
  documentation, never sources, so lane C's Research phase studies the program's
  observable contract rather than an existing codebase. `C - B` therefore measures RPI's
  value for requirements analysis, *not* for brownfield code exploration, which is the
  case RPI was designed for. A brownfield fixture is needed before generalising the
  result.
- **Tokens are recorded but not compared.** Hermes sessions write token counts into
  `run.json`; the comparison still reports wall clock and agent invocations only, because
  the reported metric has to mean the same thing for every runner the seam accepts.
- **Lane E needs a J-Space checkout to run at all.** It is skipped, not approximated,
  when the pinned artifact is unavailable (see below). A skipped lane has no outcome; do
  not read its zeroes as a treatment effect.
- **No propose-only lane.** A pure-agent lane would change execution authority and Git
  semantics, not just context treatment, so it would confound this experiment. Test it
  against whichever of A–E wins.
