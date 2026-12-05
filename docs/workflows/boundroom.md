# Boundroom: reusable workflow

> **Migration note (proposed):** [SPEC-001](https://github.com/raelldottin/boundroom/blob/main/docs/architecture/control-plane.md) and the [roadmap](https://github.com/raelldottin/boundroom/blob/main/docs/roadmap.md) propose a Kanban / self-hosted Hindsight / generated Swarm Wiki control plane above this existing harness. The JSON queue remains operational authority until a reviewed and reversible Kanban adapter cutover. The rules below continue to describe the present reusable supervisor and consumer snapshot contract; no top-layer integration is implied to be deployed. Delegation terms follow the "Direction, not current behavior" section under Agent Runner Selection: agent-native delegation (a runner such as Claude Code launching its own sub-agents) is available today; supervisor-controlled delegation is proposed and not implemented.

This workflow defines how the reusable slice harness is owned and how a repository consumes it.

## Ownership

`boundroom` is the canonical source for all reusable automation. Every consumer — Owlory included — vendors a pinned snapshot of it.

```text
boundroom (canonical) -> consumer's vendored snapshot, at one pinned commit
```

This is the explicit ownership flip that the earlier revision of this document reserved. Owlory was the initial source of truth while the harness was being extracted; it no longer is, and that statement is retired rather than left standing alongside this one.

A consumer never writes to `boundroom`. Changes to reusable automation are made here, published here, and then imported into the consumer at an exact commit. A consumer that discovers a needed harness change makes it upstream first.

The pin is what makes the snapshot reviewable: a consumer records the canonical repository identity and the full commit SHA it imported, so a reviewer can tell exactly which `boundroom` commit the vendored files came from. A moving unpinned checkout is not a canonical identity.

### Why the direction matters

The flip was forced by measurement, not preference. While Owlory was still declared the source, its manifest claimed `automation/schemas/` and `automation/benchmark/` with `delete_stale: true`. Those paths had since moved forward here — the Pydantic contract models and the benchmark lanes were added upstream — so the one-way "update" resolved to **568 insertions against 1937 deletions**, destroying five committed upstream files:

```text
automation/schemas/models.py      automation/benchmark/lanes.py
automation/schemas/generate.py    automation/benchmark/strategies.py
automation/schemas/__init__.py
```

A full inventory of the reusable boundary at that moment found 18 files identical, 15 ahead upstream, 5 upstream-only and exactly 1 diverged — **no file was ahead in the consumer**. The inversion was structural: a consumer's older inventory was deciding what the canonical repository should contain.

The rule that replaces it: the canonical source's inventory decides the content of canonical-owned destination files, and nothing else. An import may never delete a consumer's own files, a consumer-specific path, or a file simply because an older snapshot did not list it.

## Goals

- Reuse the supervised slice harness in other repositories without copying Owlory product state.
- Keep each consumer's vendored snapshot current with the canonical repository, at a pin a reviewer can check.
- Make reusable assets manifest-owned so sync behavior is deterministic and reviewable.
- Preserve Owlory-specific release, localization, UI proof, product, and SecondBrain history inside Owlory.

## Reusable Inventory

These assets are reusable or intended to become reusable with light parameterization:

- `automation/supervisor/`: queue selection, policy checks, validation ownership, diff-budget checks, fresh-run launching, and the read-only handoff review summary.
- `automation/context/build_context.py`: compact slice context bundle generation.
- `automation/prompts/`: base, slice, and review prompt fragments.
- `automation/schemas/`: the Pydantic contract models (`models.py`) and the JSON Schemas generated from them.
- `automation/vocabulary/`: the controlled vocabulary (`terms.json`) that the harness guide's proof ladder is generated from, and its generator.
- `automation/ontology/`: the control-plane model (`model.json`) and the pure resolver the supervisor's path, dependency and proof-level rules call.
- `automation/examples/`: starter queue and handoff payloads for new repositories.
- `automation/README.md`: harness behavior and operator model.
- `automation/tests/test_harness.py`: core supervisor and context-builder regression coverage.
- `Tools/clean-stop-check.py`: reusable after repository name and queue path are configurable.
- `Tools/agent-handoff.sh`: reusable after repository name, read order, and validation shortcuts are configurable.
- `pyproject.toml` `[tool.ruff]` and `[tool.ty]` sections: reusable lint and type-check configuration; a consumer copies the blocks into its own `pyproject.toml` and adjusts paths.
- Make targets for `handoff`, `clean-stop`, `automation-check`, and the lint/type checks (`uv run ruff check .`, `uv run ty check`): reusable after app-specific targets are excluded.

## Owlory-Specific Exclusions

These are consumer-owned. They are never canonical-owned, never imported, and an import may never delete them:

- `automation/queue/slices.json`: live Owlory work queue and product history.
- `automation/handoffs/`: live Owlory handoff history.
- `automation/proofs/`: app, localization, TestFlight, screenshot, and design proof artifacts.
- `automation/smoke/`: currently tied to Owlory's Xcode app, simulator, localization, and screenshot proof paths.
- Owlory-specific automation tests such as release provenance, localization drift, localized screenshots, running app smoke, and version bump tests.
- Owlory product docs under `docs/product/`, `docs/runtime/`, and most `docs/workflows/` entries that describe app behavior rather than harness behavior.
- `SecondBrain/`: Owlory operational history.
- `localization/`, `owlory_xcode/`, app resources, and generated app artifacts.
- Release tooling such as `Tools/bump-version.sh`, `Tools/set-build-number.sh`, `Tools/generate-build-info.sh`, `Tools/verify-build-provenance.sh`, `Tools/release-preflight.sh`, and `.githooks/pre-push` as currently written.
- App-specific Make targets such as `fast`, `verify`, `test-domain`, `ui-smoke`, `ui-regression`, `build-provenance`, `release-preflight`, and localization targets.

## Manifest Contract

The tracked manifest lives at `automation/reusable-manifest.json` and owns the distribution file list.

The manifest is explicit rather than glob-heavy. Each entry identifies:

- source path in the canonical repository
- destination path in the consumer
- file or directory kind
- whether executable mode should be preserved
- whether stale destination files under that owned path may be deleted
- whether the entry is reusable now or copied as a template for consumer customization
- optionally, the component it belongs to, if it isn't core (see [Optional components](#optional-components))

The sync tool rejects paths outside the repository root and outside the target root. It does not follow symlinks into untracked locations.

The manifest does not name a destination. It says what is reusable, never where it lands — that is the caller's to state with `--target`, and a manifest carrying `default_target` is rejected. The field used to hold the canonical repository's own path, which was right while Owlory was the source and became a `--sync` away from writing outward the moment the direction flipped.

## Releases

To move a consumer to a new release, check which versions you have, or roll back, see [Upgrading, version skew and rolling back](https://github.com/raelldottin/boundroom/blob/main/docs/workflows/upgrading.md).

Consumers sync from a release tag, not from whatever `main` happens to be. A release is a semver tag `vMAJOR.MINOR.PATCH` (optionally `-prerelease`) on a commit that is already on `main`. `.github/workflows/release.yml` runs on the tag push and publishes `boundroom-<tag>.tar.gz` with a `.sha256` beside it, and attests the archive's build provenance.

A maintainer tags, on `main`, after the change has merged through the ruleset. Nothing else creates tags:

```bash
git fetch origin
git tag -a v0.1.0 origin/main -m "v0.1.0"
git push origin v0.1.0
```

The workflow refuses a tag that is not semver, a tag with no section in `CHANGELOG.md` (`Tools/changelog_section.py`), a tag that any plugin manifest under `plugins/boundroom/` does not declare (`Tools/check_plugin_version.py`: a tag `v0.2.0` needs `"version": "0.2.0"` in all three; see [SPEC-002](https://github.com/raelldottin/boundroom/blob/main/docs/architecture/agent-plugin.md#versions-and-releases)), and a tag whose commit is not reachable from `origin/main`. It reruns `make reusable-check` on the same support matrix as `lint.yml`, Python 3.11 to 3.14 on Linux and Python 3.12 on macOS, and then stages the archive by running this sync tool's own `--sync` with every protection on (`--pin` set to the tagged commit, `--expect-remote`, a clean source, the quality gate and the runtime check) into an empty directory. The archive is therefore the manifest's distributed tree, byte for byte what a consumer's `--sync` at that commit writes into an empty target. Nothing is listed twice.

The release notes are the tag's section of [`CHANGELOG.md`](https://github.com/raelldottin/boundroom/blob/main/CHANGELOG.md), followed by the commit and the command to verify the archive. A pull request that changes what a consumer sees adds a line under **Unreleased**, and the release pull request moves those lines under a new `## <version> (<YYYY-MM-DD>)` heading, below an empty **Unreleased**.

Before the archive is published, a separate job signs SLSA build provenance for it with GitHub artifact attestations (`actions/attest`). Only that job can mint the signing token, and it runs no repository code.

What the version means to a consumer: before 1.0, a patch release fixes things and removes nothing, and a minor release may change a default or remove what an earlier release deprecated with a warning. The [compatibility and deprecation policy](https://github.com/raelldottin/boundroom/blob/main/docs/reference/compatibility.md) gives the rules for each surface.

To verify a release, check that GitHub's release workflow built the archive from this repository, check it against its checksum, then confirm that the tag's commit is the one you pin:

```bash
gh release download <tag> -R raelldottin/boundroom
gh attestation verify boundroom-<tag>.tar.gz --repo raelldottin/boundroom \
  --signer-workflow raelldottin/boundroom/.github/workflows/release.yml
sha256sum -c boundroom-<tag>.tar.gz.sha256
git -C <canonical-checkout> rev-parse '<tag>^{commit}'
```

Releases up to v0.4.0 have no attestation. For those, the checksum and the tag's commit are the check.

A consumer still imports through `Tools/boundroom-sync.sh` from a canonical checkout. It checks out the tag and passes that commit as `--pin`, which is what goes in the consumer's lock: `automation/boundroom.lock`, or `automation/repo-automation.lock` in a consumer that adopted Boundroom before 0.3.0 and hasn't renamed it. The archive is for inspecting and diffing a release; the sync tool's protections still apply to the import.

## Sync Contract

Use `Tools/boundroom-sync.sh` for manifest-owned sync:

- `--check`: report drift between the canonical source and a consumer's vendored snapshot without changing files.
- `--sync`: update a consumer's vendored snapshot to match the manifest at the pinned canonical commit.
- `--status`: read-only. Report the consumer's lock and pin, compare it with `--desired <tag-or-sha>`, report drift and whether the consumer's worktree is clean, and print the update and rollback commands without running them ([Check your pin](https://github.com/raelldottin/boundroom/blob/main/docs/workflows/upgrading.md#check-your-pin)).
- `--import`: the explicit mutating path; require the canonical source to be clean and published at the pinned commit, import canonical-owned files inward, then verify `--check` passes. There is no outward `--auto-update`; it was the destructive direction and is removed.
- `--omit <component>`: leave out an optional component the manifest declares, such as `benchmark` ([Optional components](#optional-components)). Repeat it for more than one.
- `--target <path>`: **required.** The consumer to write into. There is no default, and it may not be the canonical repository or another checkout of it.
- `--source <path>` and `--manifest <path>`: test hooks for temp repositories and alternate manifests.

### Optional components

Most of the manifest is core, which every consumer gets. The manifest's `optional_components` block names the parts a consumer can leave out, and each of their entries sets `"component"` to that name. Today there is one, `benchmark`: the effectiveness benchmark under `automation/benchmark/`, its tests, its fixture and [its guide](https://github.com/raelldottin/boundroom/blob/main/docs/workflows/effectiveness-benchmark.md). The supervisor never imports it, a test fails if any core Python or shell file names its package or a file it ships, and you don't need it to supervise a Claude Code or Codex runner.

To leave it out, pass `--omit benchmark`:

```bash
Tools/boundroom-sync.sh --sync --omit benchmark --target <consumer> --pin <full-sha> --expect-remote <url>
```

The sync then writes none of the component's files. It removes any that an earlier sync left, and for a directory only Boundroom writes, such as `automation/benchmark/`, it removes the whole directory. It never removes a template, and it refuses to remove a file with uncommitted changes, the same as for any other file it would change.

Pass the same `--omit` to every `--check`, `--sync` and `--status`, usually from the consumer's Makefile, alongside `--pin`. Without it, `--check` reports the component's files as missing, and the next `--sync` puts them back. `--status --omit benchmark` carries the flag into the commands it prints, except for commands at a release from before optional components. Those releases have no `--omit` and sync everything.

`--omit` refuses a name the manifest doesn't declare. A manifest entry that names an undeclared component is refused too. A sync tool from before optional components ignores both fields and syncs everything.

### Canonical quality gate

`make reusable-check` is this repository's one named quality contract. It owns which tools run — currently `ruff check`, `ruff format --check`, `ty`, the JSON Schema drift check and the automation test suite — so consumers ask a single question instead of tracking the toolchain:

```bash
make reusable-check
```

The sync tool invokes it as the import preflight (protection 8). Adding or replacing a check here changes nothing on the consumer side.

### Declared runtime dependencies

Source provenance is identity, the quality gate is source quality, and this is consumer compatibility — three separate facts, checked in that order:

```text
canonical source: provenance ✓ + reusable-check ✓
consumer:         runtime dependency ✓
                        ↓
                  plan and write the import
```

```json
{
  "version": 1,
  "runtime": {
    "python": {
      "dependencies": [
        {
          "distribution": "pydantic",
          "import_name": "pydantic",
          "minimum_major": 2,
          "maximum_major_exclusive": 3
        }
      ]
    }
  },
  "entries": []
}
```

Majors only, on purpose: the check is `2 <= major < 3` read from `importlib.metadata.version()`, not a PEP 508 implementation, so no package-manager dependency appears inside the dependency checker.

The manifest stays at `version: 1`. A sync tool predating this block ignores it and enforces nothing, so runtime enforcement begins with a tool that understands it. Negotiating manifest/tool compatibility is a separate problem, worth solving only if heterogeneous consumer tool versions ever need to coexist.

The tool must be idempotent. Running `--sync` twice against the same source should produce no second change. Running `--check` after a successful sync should pass.

Stale-file deletion is allowed only under manifest-owned destination paths in the consumer, and only for files the canonical source does not track. The tool must not clean arbitrary files, and it must never delete anything in `boundroom`.

## Import Contract

A consumer imports canonical files inward. It never updates this repository outward, and no ordinary `git push` in a consumer may rewrite either repository.

The operation is split so that reading is never coupled to mutating:

- `make repo-automation-check` is **read-only**. It reports whether the vendored snapshot still matches the pinned canonical commit, and exits non-zero on drift without changing a byte.
- `make repo-automation-import` is the only mutating path, and it is explicit. It imports canonical-owned files at the pinned commit.

A consumer's pre-push hook runs the read-only check, never the import. When the check fails it refuses the push and states the remediation in upstream-first order:

1. make the reusable change in `boundroom`
2. publish it there
3. import that exact commit into the consumer
4. commit the updated pin together with the imported snapshot
5. retry the push

No automatic external mutation, and no hidden cross-repository commits.

### Import protections

These are enforced in `Tools/boundroom-sync.sh` itself, not in a consumer's Makefile, so they hold however the tool is invoked. Each one refuses with a non-zero exit and changes nothing — the import is planned in full before a single file is written, so a refusal leaves the consumer byte-for-byte unchanged rather than half-imported.

1. **No outward mutation.** Importing into the canonical source, into anything inside it, or into anything containing it, is refused — and so is importing into any *other* checkout of the canonical repository, identified by a shared git directory or by an `origin` that matches the canonical remote. Path containment alone does not establish identity: two checkouts sitting side by side contain neither the other, so the destructive case looks like an ordinary import right up until `delete_stale` runs. `--auto-update` — the mode that once resolved to deleting 1937 lines of committed canonical work — has been removed, and no flag re-enables it. There is also no default destination: `--target` is required, and a manifest carrying `default_target` is rejected rather than ignored.
2. **The canonical commit is explicit.** `--sync` requires `--pin <full-sha>`.
3. **Repository identity is verified.** The source's `origin` must equal `--expect-remote`. A source with no `origin` fails; it cannot state what repository it is, which is the case the check exists for.
4. **The source must be published and clean.** Uncommitted content is unpublished by definition, and the source must be at the pinned commit, not merely near it.
5. **Consumer-owned destinations are never importable.** A manifest entry may not target `.githooks/`, `Makefile`, `automation/queue/`, `automation/handoffs/`, `automation/proofs/`, `automation/repo-automation.lock`, app code or release tooling — nor any *ancestor* of them, since a `delete_stale` directory entry rooted at `automation` would sweep the queue without ever naming it. Comparison is casefolded, because on APFS and NTFS a destination of `makefile` is the file being protected. Unlike the source-side check there is no manifest opt-out. The lock file is on this list because the consumer's Makefile reads it and passes the values to this tool: whoever writes the lock chooses what the consumer's `make` executes.
6. **Stale deletion stays inside what the canonical side owns.** Because (5) is enforced when the manifest is parsed, `delete_stale` can only ever reach canonical-owned destinations.
7. **Locally modified files are never clobbered.** A tracked destination file with uncommitted consumer edits stops the import; that work exists in neither history. Template entries are additionally not overwritten by an ordinary import. This check fails closed: a consumer that is not under version control has nothing to protect and imports normally, but any *other* Git failure — dubious ownership, a missing `git` — refuses the import rather than silently proceeding without the guard.

8. **The canonical snapshot must pass the canonical quality gate.** Provenance establishes identity, not quality: a source can sit at the pinned commit, on the right remote, with a clean worktree, and still be lint-red or schema-drifted — canonical `main` was exactly that for two commits on 2026-09-15. Before any file is read for import, the tool runs `--quality-command` (default `make reusable-check`) in the *source* checkout and refuses the import if it exits non-zero, quoting the tail of its output. The gate is named rather than enumerated: the tool never learns which linters exist this month, and adding a check to `reusable-check` needs no change on the consumer side. A gate that cannot be run at all is a refusal, not a pass.

9. **The consumer must be able to run what it vendors.** A manifest may declare the Python distributions the imported code needs in `runtime.python.dependencies`, each as a distribution name plus a supported major range. Before anything is planned or written, the tool asks the *consumer's* interpreter — `--runtime-python`, defaulting to the interpreter running the tool — what it has installed, via `importlib.metadata` only, so the dependency checker needs no dependency of its own. A missing or out-of-range distribution refuses the import with `missing_runtime_dependency: pydantic>=2,<3`, and `(found 1.10.15)` when a version is present but unsupported. A manifest that declares nothing enforces nothing.

Protections 2, 3, 4 and 8 can be waived together with `--allow-unverified-source` for local development. It prints a warning, the consumer's `make` targets never pass it, and it cannot waive 1, 5, 6, 7 or 9. Protection 9 is deliberately outside that waiver: trusting an unpublished source is a different claim from being able to execute the code it carries.

Cleanliness is not provenance: the destructive 2026-09-14 run was against a clean worktree on the correct branch. What it lacked was any statement of which commit it was meant to be.

`automation/tests/test_boundroom_sync.py` holds one test per protection. Consumers are expected to keep equivalents against their own vendored checkout.

## Consumer Repository Contract

A future repository should consume `boundroom` as a reusable package or template, then own its repo-specific configuration:

- repository name and read order
- domain or work-area docs
- validation commands and proof levels
- local queue file
- handoff directory
- prompt fragments if local policy differs
- Make targets that map to that repository's build and test commands

New repositories must start from examples or templates, not Owlory's live queue, handoffs, proofs, or SecondBrain history.

## Operator Status

Before a slice, `automation/supervisor/operator_status.py` reports what the supervisor would do next, and from what:

```bash
python3 automation/supervisor/operator_status.py
python3 automation/supervisor/operator_status.py --board-dir <board-dir> --overlay <overlay.json> --json
```

`python3 -m automation.supervisor.operator_status` runs the same command. The plugin's `boundroom-status` skill runs it first.

It reports:

- the Boundroom version, from `plugins/boundroom/plugin.json`. A consumer's synced copy has no plugin directory, so there the version is `null` and the sync pin identifies the copy;
- the sync pin from `automation/boundroom.lock`, or from `automation/repo-automation.lock` in a consumer that adopted before 0.3.0: which file, and its `commit`, `remote`, `repository` and `imported_at`. With no lock, as in Boundroom itself, the pin is `null`;
- the mode: the JSON queue, or a board projected through its overlay, with the board's revision;
- the next eligible slice, the blocked and deferred slices with their entry conditions and unblockers, and queued slices still waiting on dependencies. It selects with the same functions as `run_next.py --dry-run --include-blocked`;
- the reasons `run_next.py` would refuse to start: a slice already in progress, nothing eligible, a dirty path outside the next slice's scope, no agent command, or a board inside the repository;
- lanes, with the JSON queue: the `run_lanes` run in progress, if any, how many lanes it runs now, its lanes and their worktrees, attempts a stopped run left unreconciled, with `next_step: recover` and the `run_lanes --recover` hint when that run was killed, and slices a lane in flight holds back ([run_lanes reference](https://github.com/raelldottin/boundroom/blob/main/docs/reference/run-lanes.md#telemetry-and-status)). With a board, `lanes` is `null`;
- telemetry: the mode a run started now would use, the destination's kind (`off`, `file` or `otlp`), capture and runner levels, whether `BOUNDROOM_OFFLINE` is on, the keys of your resource attributes, whether your operator file was read, and any refusal. It never shows the endpoint, a header or an attribute's value. The operator file lives in your home directory, so its path is left out of the files read;
- provenance: the HEAD commit, whether the worktree is clean, and every repository file it read.

`--json` prints one object whose `schema` is `boundroom.operator-status/1`. The command writes nothing: no queue, board, handoff, lock or state file. It takes no lock, so a run starting meanwhile isn't refused. Its only subprocesses are the read-only `git rev-parse`, `git diff`, `git ls-files` and `git worktree list` calls the supervisor already uses. Run as a file path, it writes no bytecode either; under `python3 -m`, set `PYTHONDONTWRITEBYTECODE=1` for the same. It exits 0 when it printed the report, and 1 when it printed it but could not read the queue, the board or git.

The report is advice for a person. It does not run a slice, and it is not independent verification.

## Reviewing a Handoff

After a slice, `automation/supervisor/handoff_summary.py` prints a short review summary, so a reviewer doesn't have to read the raw JSON:

```bash
python3 automation/supervisor/handoff_summary.py \
  --handoff automation/handoffs/<artifact>.json \
  --report report.json
```

`--report` takes the supervisor's report saved as a file: the decision report `run_next.py` prints after the slice, or the output of `evaluate_handoff.py`. `evaluate_handoff.py` prints only its report, so you can redirect it to a file. `run_next.py` also passes the agent's own output through to stdout, so copy its final JSON object into the file instead. Add `--json` for tools.

The summary keeps two sources apart. The handoff holds the agent's own claims, and the summary never presents them as verified. The report is the supervisor's independent evidence: its decision and reason, the files it saw outside scope, its validation replays, and missing proofs. Without a report, the summary says the handoff is **not independently verified**. Only `evaluate_handoff.py`'s report records the base and head commits. With `run_next.py`'s report, the head commit is the agent's claimed `verified_commit_sha` and is labelled as a claim.

The summary ends with a safe next action taken from the report, such as a person reviewing and approving, fixing a named failing validation, or "no action: queue stop". It never says to run the next slice. The tool reads its two inputs and nothing else. It changes no file, runs no subprocess, escapes terminal control characters in agent-written text, and truncates long lists with a count. An unreadable or malformed input exits with status 2.

## Running Lanes from a Dynamic Workflow

`automation/supervisor/run_lanes.py` runs queued slices each in its own Git worktree, a lane, and several at once when the queue's `policy.max_lanes` allows it ([reference](https://github.com/raelldottin/boundroom/blob/main/docs/reference/run-lanes.md), [SPEC-014](https://github.com/raelldottin/boundroom/blob/main/docs/architecture/supervised-lanes.md)). A dynamic workflow, such as a Claude Code Workflow script, a Hermes delegation or a plain script, calls it as **one step** and reads what it reports. The plugin's `boundroom-run-lanes` skill is that step for a person in a harness: it previews the run, runs `run_lanes` once, reports, and stops.

The workflow doesn't pick slices or start runners. `run_lanes` admits the slices, starts a fresh runner for each lane, judges each one with the same gates as `run_next`, and integrates the ones that pass. The workflow's part is to start it once and read its output:

- `run_lanes --dry-run` prints `lanes:` lines on stderr: the ceiling, the slices it would start first, each slice it holds and why, and the worst-case session time of those first slices. It launches no agent and changes nothing.
- One `run_lanes` run starts slices until nothing is left to start: at most `max_lanes` at a time, and at most the queue's `consecutive_autonomous_limit` in total, child lanes included. `--single-slice` makes it one.
- `run_lanes` prints one decision report per lane on stdout, in the shape `run_next` prints, in the order the lanes ended, mixed with the runners' own output. With `--report-file <file outside the repository>` it also appends each one to that file as a JSON line, so use a new file for each run. A report's `lane` block gives `merge_commit` (`null` for a fast-forward), `worktree_kept` and the `worktree`. A report about a slice refused before its claim has no `lane` block.
- The exit code is the first lane's that stopped the run with a code other than 0, or 0. [Exit codes](https://github.com/raelldottin/boundroom/blob/main/docs/reference/exit-codes.md#automationsupervisorrun_lanespy) lists the refusals.

### A Claude Code Workflow recipe

A Claude Code Workflow script orchestrates subagents and has no shell of its own, so one subagent runs the commands and returns the reports as structured data. The script takes the report file's path through `args`, because a script can't make a temporary file. Pass a path outside the repository that doesn't exist yet. A run can outlast a command timeout, and a timeout that kills `run_lanes` records every running lane's slice `failed`, so the subagent runs it as a background command and waits for it to end:

```js
export const meta = {
  name: 'boundroom-lanes',
  description: "Run this repository's Boundroom lane controller once and summarise its decision reports",
  phases: [{ title: 'Run lanes' }, { title: 'Explain failures' }],
}

const RUN = {
  type: 'object',
  properties: {
    ran: { type: 'boolean' },
    exit_code: { type: ['integer', 'null'] },
    preview: { type: 'array', items: { type: 'string' } },
    stops: { type: 'array', items: { type: 'string' } },
    lanes: {
      type: 'array',
      items: {
        type: 'object',
        properties: {
          slice_id: { type: 'string' },
          decision: { type: 'string' },
          queue_status: { type: 'string' },
          reason: { type: ['string', 'null'] },
          merge_commit: { type: ['string', 'null'] },
          worktree: { type: ['string', 'null'] },
          worktree_kept: { type: ['boolean', 'null'] },
        },
        required: ['slice_id', 'decision', 'queue_status'],
      },
    },
  },
  required: ['ran', 'exit_code', 'preview', 'stops', 'lanes'],
}

// A plain absolute path only, so it can go on a command line unquoted.
if (!args || !/^\/[A-Za-z0-9._\/-]+$/.test(args.reportFile || '')) {
  return 'pass args.reportFile: an absolute path outside the repository that does not exist yet'
}

phase('Run lanes')
const run = await agent(
  'From the repository root, run `python3 automation/supervisor/run_lanes.py --dry-run` and keep its `lanes:` lines ' +
  'and its exit code. If it exits 0 and would start a slice, and ' + args.reportFile + ' does not exist, run ' +
  '`python3 automation/supervisor/run_lanes.py --report-file ' + args.reportFile + '` once, as a background command; ' +
  'if the file exists, do not run it, and add "report file exists" to the `stop:` lines. ' +
  'Do not return until that command has exited: wait for the notice that it ended. Add no other flag, edit nothing, ' +
  'and run nothing else. Return `ran` (whether the run started), the exit code of the run, or of the dry run when ' +
  'the run did not start (null when neither ran), the `lanes:` lines, every `stop:` line, and one entry per line of ' +
  'the report file, with null for a field a report lacks.',
  { schema: RUN },
)
if (!run) return 'run_lanes did not report'

phase('Explain failures')
const kept = run.lanes.filter(lane => lane.worktree_kept === true)
const notes = await pipeline(kept, lane => agent(
  'Read-only: explain for a person why slice ' + lane.slice_id + ' ended ' + lane.queue_status + ': ' + lane.reason +
  ' Its kept worktree is ' + lane.worktree + '. Change nothing there, and do not remove it.',
))
return { ...run, notes }
```

The second phase only explains. A person decides what happens to a kept worktree, and whether to run again.

Don't resume this workflow after an interruption. A resumed workflow runs again any step that hadn't finished, and the "Run lanes" step would then start a second `run_lanes`. Stopping the workflow can also stop the subagent's command, which stops every running lane. Instead, check the queue with the `boundroom-status` skill and `run_lanes --reconcile --dry-run`, and ask a person.

### What the workflow must not do

These are rules for whoever writes the workflow. `run_lanes` and the supervisor's gates are what enforce the run: the ceiling it won't raise, the run lock, admission, every lane's scope, file budget, handoff and validation checks, and the integration validations at each merge commit.

- **Pick slices.** Name no slice to run, reorder nothing, and don't edit the queue. Admission is the supervisor's.
- **Start runners.** Don't give a subagent a slice's work, in a worktree or anywhere else. `run_lanes` starts every lane's runner, and only its runners' work is judged and lands.
- **Raise the ceiling or the budget.** Pass `--max-lanes` only to lower the queue's `max_lanes` when the person asked, and never `--autonomous-limit`. Raising `max_lanes`, naming `integration_validations` or giving a slice `delegation` is a reviewed change to the queue, made by a person, because more lanes are more agent sessions.
- **Self-chain.** Call `run_lanes` once per workflow run. Don't loop on it, start it again when it returns, or run `run_next` after it. Run `--reconcile`, which changes the queue, only after a person says yes.
- **Push or merge.** The lanes land on the repository's own branch, which reaches `main` the way that repository's changes always do: in Boundroom, a pull request with required checks and a person's approval.
- **Run on a schedule.** Running the workflow or `run_lanes` on a schedule, in a loop or from CI is a schedule, and a schedule needs a person's approval.

A lane's runner may use its own sub-agents, such as a Claude Code Workflow, inside its lane: that is agent-native delegation, bound by the lane's scope and gates. `run_next` and `run_lanes` refuse to start when `BOUNDROOM_SUPERVISOR_SLICE_ID` is set, as the runner wrapper `run_agent.sh` sets it for the runner it launches, or when another run holds the run lock. That is a check, not a guarantee: the rule that only the supervisor admits the next slice still holds as a rule.

## Clean GitHub Stop Contract

Reusable automation assumes every task ends with a clean GitHub stop across all touched repositories. A clean stop requires:

1. all changes committed in logical commits
2. the current branch pushed to its GitHub upstream
3. `git status --short` returning no output
4. `git rev-list --left-right --count HEAD...@{u}` returning `0 0`

This applies even in multi-agent workspaces. If another agent leaves dirt in a repo, inspect it, commit or deliberately preserve it, push the resulting branch, and report the exact state. If a branch has no upstream, credentials fail, or a push is rejected, record that blocker explicitly and do not call the stop clean.

## Agent Runner Selection

`automation/supervisor/run_agent.sh` is the reusable launch wrapper for fresh slice agents. The runner it launches is the agent harness the invocation came from, one to one, so no consumer queue has to change `policy.agent_command_template` per agent:

```text
originating harness     boundroom runner
Codex                -> Codex
Claude Code          -> Claude Code
Hermes               -> Hermes
CI / cron / a shell  -> BOUNDROOM_AGENT_RUNNER, which is then required
```

The default, `auto`, walks the wrapper's ancestors and takes the **nearest** one that is a harness, so Claude Code driving a Hermes session that runs the supervisor launches Hermes. A process counts by its executable's own name - or, under `node`/`python`/`bun`, its script's - never by a word on its command line: `headroom wrap claude` is a wrapper, and a path under `~/.claude` is not Claude Code. Inherited markers such as `CLAUDECODE` are not consulted, because a Hermes child inherits them from a Claude Code above it.

An explicit runner is honoured when no harness encloses the invocation, or when it names the one that does. One that contradicts the enclosing harness is refused (exit 78) rather than silently obeyed or silently overridden. A headless invocation with no explicit runner also exits 78: there is no original agent to preserve, and picking whichever CLI happens to be installed is exactly what let a Hermes-originated run launch Codex. Headless operators choose with:

```bash
BOUNDROOM_AGENT_RUNNER=claude python3 automation/supervisor/run_next.py
BOUNDROOM_AGENT_RUNNER=codex python3 automation/supervisor/run_next.py
BOUNDROOM_AGENT_RUNNER=hermes python3 automation/supervisor/run_next.py
```

Codex runs with the existing no-approval, workspace-write invocation. Claude Code runs non-interactively with prompt stdin, `--print`, `--input-format text`, `--no-session-persistence`, and `--add-dir <repo_root>`. Under the supervisor, its permissions come from the runner profile (SPEC-008): `bounded` by default, which runs `--permission-mode dontAsk` with the slice's own allowlist, a sandbox and a $5 budget cap. Run without the supervisor, or with only `BOUNDROOM_CLAUDE_PERMISSION_MODE` set, it uses that mode, `bypassPermissions` by default. Hermes runs one-shot with `--ignore-rules` and `--in <repo_root>` in a fresh `HERMES_HOME` seeded with `automation/supervisor/hermes-benchmark.yaml`; it takes its provider and model from `HERMES_INFERENCE_PROVIDER` and `HERMES_INFERENCE_MODEL`. The wrapper sets `HERMES_SAFE_MODE=1` in the environment rather than passing `--safe-mode`, because the flag also sets `HERMES_IGNORE_USER_CONFIG` and would throw that config profile away. Plugins, MCP servers, webhooks, shell hooks, `AGENTS.md`/memory injection and preloaded skills are all off; the deployed posture is kept. It also exports `TERMINAL_CWD=<repo_root>`: `--in` moves the process, but the terminal, file and code_execution tools prefer `TERMINAL_CWD` when they resolve their own working directory, and an unset one puts the session's edits outside the checkout it was given. The toolset is pinned to `terminal,file,code_execution,todo` because the default set includes `delegate_task`, `memory` and `session_search`, and a run that delegates or remembers is no longer the run that was dispatched. The fresh home has no `.env`, so credentials come from the environment. `BOUNDROOM_HERMES_USAGE_DIR` collects a per-session usage report and the controls it ran under.

Consumer repositories can override executable names with `BOUNDROOM_CODEX_BIN` or `BOUNDROOM_CLAUDE_BIN`. `OWLORY_CODEX_BIN` and the other old names were removed in v0.7.0, and a run refuses one that is still set. Consumers that require a stricter Claude local policy can set `BOUNDROOM_CLAUDE_PERMISSION_MODE` to another Claude Code permission mode.

### Runner selection outcomes

| Invocation | `BOUNDROOM_AGENT_RUNNER` | Result |
| --- | --- | --- |
| Inside Hermes, Claude Code or Codex | unset or `auto` | the nearest enclosing harness runs the slice |
| Inside Hermes, Claude Code or Codex | names that same harness | that harness runs the slice |
| Inside Hermes, Claude Code or Codex | names a different harness | refused, exit 78 |
| Headless (CI, cron, a plain shell) | unset or `auto` | exit 78; headless runs must name a runner |
| Headless (CI, cron, a plain shell) | `codex`, `claude` or `hermes` | that runner runs the slice |
| Anywhere | any other value | exit 64 |

`--sandbox-probe` is the exception: it always uses Hermes and skips runner selection, because it makes one no-model terminal call and launches no agent. The wrapper has other exit codes too (missing files, an existing handoff, a missing CLI); this table covers runner selection only.

### Direction, not current behavior

The points below describe where the harness is heading. None of them changes what `run_agent.sh` does today.

- **Hermes as orchestration engine.** Hermes is the preferred orchestration engine for the proposed Kanban/Hindsight/Swarm Wiki control plane (proposed in raelldottin/boundroom#69 and raelldottin/boundroom#70). It is **not** the supervisor's default runner: the default stays `auto`, which follows the originating harness. Claude Code and Codex remain supported execution options.
- **Roles are responsibilities.** Researcher, implementer, tester and reviewer are intended as logical responsibilities. They are not fixed assignments to a particular product; any supported runner may carry any of them.
- **Two kinds of delegation.**
  - *Agent-native delegation* (available today): Claude Code may launch its own sub-agents with its existing capabilities, because the Claude Code runner sets no tool restrictions. The `delegate_task` removal is a Hermes-only toolset pin. Agent-native delegation is not supervisor-controlled delegation.
  - *Supervisor-controlled delegation* (implemented only through `run_lanes`): for a slice whose queue entry has `delegation`, the slice's runner may hand `run_lanes` a lane plan, which the supervisor checks, runs as child lanes with permissions and budgets taken from the checked plan, and judges child by child and then as one slice ([lane plans](https://github.com/raelldottin/boundroom/blob/main/docs/reference/run-lanes.md#lane-plans-delegation-inside-a-slice)). `run_next`, the wrapper and the boards don't run lane plans.
  - *Future requirement, not current behavior:* native sub-agent activity must not bypass the supervisor's execution controls. Implementing it requires its own design, authorization and testing.
- **The benchmark is unchanged.** Every effectiveness-benchmark lane continues to run on an explicitly selected runner: `.github/workflows/effectiveness-benchmark.yml` sets `BOUNDROOM_AGENT_RUNNER: hermes`, and each lane session (one per phase for the multi-phase lanes) runs as a separate, fresh Hermes process.

## Telemetry (optional)

[SPEC-006](https://github.com/raelldottin/boundroom/blob/main/docs/architecture/agent-telemetry.md) lets a run be traced to a destination the user chooses. It is **off by default**: with no setting anywhere, nothing is imported, written or sent.

- It turns on only with both a mode and a destination: `--telemetry file --telemetry-file-dir <absolute dir outside the repository>`, or `--telemetry otlp --telemetry-endpoint <your https endpoint>`. The same settings can come from `BOUNDROOM_TELEMETRY_*` variables or `~/.config/boundroom/telemetry.json`.
- `--no-telemetry` or `BOUNDROOM_TELEMETRY=off` turns it off whatever anything else says.
- A repository's queue policy may hold a `telemetry` block that only reduces: turn it off, lower capture or runner telemetry, or name the environment. It can't choose a destination or turn telemetry on.
- `OTEL_*` and `LOGFIRE_*` variables set for other tools are ignored.
- The SDK is the optional `boundroom[telemetry]` extra; without it, telemetry stays off with a warning, or the run refuses to start when `--telemetry-required` is set.
- Every report carries a `telemetry` block naming the mode, the destination's scheme and host only, the keys of your resource attributes, and which source turned it on.
- Metrics come with the spans, from one catalogue in SPEC-006: run counts and durations, slice decisions, agent session durations, validation replays and sync changes. File mode writes `<run_id>.metrics.jsonl` beside `<run_id>.spans.jsonl`; otlp mode sends them once, at the end of the run, to your endpoint's `/v1/metrics`.
- An [example Grafana dashboard](https://github.com/raelldottin/boundroom/blob/main/automation/examples/telemetry/README.md) shows every instrument in the catalogue, from a Prometheus-compatible backend you run that receives the OTLP metrics, with sample data to try it on. A consumer's sync copies it into `automation/examples/telemetry/` once, as a template.
- A failed or blocked step's span has the ERROR status with a short reason code. An exception is recorded by its class only, never its message.
- `BOUNDROOM_TELEMETRY_RESOURCE_ATTRIBUTES=team.name=payments,...`, or `resource_attributes` in the operator file, labels every span and data point. The repository can't set it.
- `BOUNDROOM_OFFLINE=1` refuses every connection Boundroom itself would make: otlp telemetry and the Hindsight memory client. File mode still works. A run that requires otlp telemetry stops before anything is claimed.

## Bootstrap Status

As of 2026-05-21, `/Users/raelldottin/Documents/Personal/repo-automation` is initialized as a Git repository on `main`. The bootstrap commit is `6ab871bbf957df24e648b02ef002c0efa2d7c609`. Exact publication commits are recorded in Owlory handoffs so this manifest-synced workflow doc does not have to change for every external commit.

The bootstrap commit was populated only by `Tools/repo-automation-sync.sh --sync --target /Users/raelldottin/Documents/Personal/repo-automation`, then verified with:

```bash
Tools/repo-automation-sync.sh --check --target /Users/raelldottin/Documents/Personal/repo-automation
```

## Remote Status

The external repository remote is:

```text
https://github.com/raelldottin/boundroom.git
```

`main` tracks `origin/main`, and `git -C /Users/raelldottin/Documents/Personal/repo-automation rev-list --left-right --count HEAD...@{u}` returns `0 0`.

The GitHub repository also exposes the SSH URL `git@github.com:raelldottin/boundroom.git`, but this machine does not currently have GitHub SSH key authentication configured. Publication used the GitHub CLI authenticated HTTPS path.

## Consumer Adoption Bootstrap

A non-Owlory repository can adopt the reusable automation package by syncing the
manifest-owned subset from `boundroom` and then committing it into a fresh local Git
repository. The exact sequence proven by `RepoAutomationConsumerAdoptionSmokeTests`
in `automation/tests/test_boundroom_sync.py` is:

1. Create the consumer directory and run

   ```bash
   Tools/boundroom-sync.sh --sync --target <consumer-path>
   ```

   from inside Owlory. The manifest at `automation/reusable-manifest.json` decides
   what lands. The sync tool writes only under `automation/` and
   `docs/workflows/`, and to `THIRD-PARTY-NOTICES.md` and its own
   `Tools/*-sync.sh` files. Inside those it still refuses the consumer's live
   queue, handoffs, proofs, smoke results, lock and runner rules, and it never
   ships the canonical repository's own live state, `Makefile` or hooks. No
   manifest key opts out.

2. From the consumer directory:

   ```bash
   git init -b main
   git config user.email <consumer-email>
   git config user.name <consumer-name>
   git add -A
   git commit -m "Bootstrap reusable automation"
   ```

   The supervisor and `make repo-automation-import` both require a clean Git
   working tree. The very first sync produces many untracked files, so the
   bootstrap commit must happen before normal automation runs.

3. Provide the repo-specific local state the reusable assets expect:

   - `automation/queue/slices.json` — copy `automation/examples/example-slices.json`
     as a starting point and rewrite it for the consumer's own slices.
   - `automation/handoffs/` — create the directory; the supervisor writes
     handoff artifacts here.
   - `.gitignore` entry for `__pycache__/`, or invocations should set
     `PYTHONDONTWRITEBYTECODE=1`. Without one of those, supervisor runs
     leave pycache files that the supervisor's own dirty-tree check then
     refuses on the next invocation.

4. Smoke-verify by running the supervisor inside the consumer:

   ```bash
   PYTHONDONTWRITEBYTECODE=1 python3 automation/supervisor/run_next.py --dry-run
   ```

   The dry-run prints `selected_slice` plus a handoff path that resolves under
   the consumer repo (not Owlory). `automation/supervisor/run_next.py` derives
   `REPO_ROOT` from its own file location, so syncing the supervisor file tree
   into the consumer is what makes it operate on the consumer's queue.

### Known consumer-side failure modes

The smoke test asserts the friendly message shape so future changes to the
reusable supervisor do not silently regress it back into raw tracebacks. The
common consumer-side failure modes now exit with code 2 and a two-line
`stop: <reason>` + `hint: <fix>` shape:

- Missing `automation/queue/slices.json` (either via
  `automation/supervisor/run_next.py` or `automation/context/build_context.py`):

  ```text
  stop: queue file not found: <path>
  hint: copy automation/examples/example-slices.json to that path and edit it for this repository's slices.
  ```

- Running the supervisor outside a Git working tree:

  ```text
  stop: not a Git repository: <consumer path>
  hint: run 'git init -b main' in this directory, commit the bootstrap, then re-run.
  ```

- Running the supervisor on a dirty working tree returns the supervisor's own
  `stop: repo is dirty outside the next slice scope` message and a non-zero
  exit code. This path was already friendly before this slice.

The friendly messages flow through a `policy.ConfigError` exception raised by
`automation/supervisor/policy.py` (`load_json`, `load_queue`, `git_dirty_paths`)
and caught at the CLI entry points (`run_next.py:_cli_entry`,
`build_context.py:_cli_entry`).

### Manual steps that remain for a real consumer

These are not covered by the smoke test and require explicit per-repository
work:

- A consumer-specific `Makefile` with targets that map to the consumer's own
  build, test, and validation commands. The reusable tree does not ship a
  Makefile because Owlory's targets are app-specific.
- A consumer-specific `AGENTS.md` (or equivalent) that names the consumer's
  read order, allowed paths, and validation expectations.
- Optional `core.hooksPath` configuration if the consumer wants the same
  commit-msg or pre-push behavior as Owlory.
- Optional override of the prompt fragments under `automation/prompts/` if the
  consumer needs different policy language (see Customizing prompt fragments
  below).
- Optional update of the `[tool.ty]` paths in `pyproject.toml` if the consumer
  wants its own Python paths type-checked.
- A consumer-specific remote (e.g., `git remote add origin <url>`) and an
  initial push. The smoke test does not exercise remote publication.

### Customizing prompt fragments

`automation/supervisor/run_next.py:render_prompt` reads
`automation/prompts/base.md` and `automation/prompts/slice.md` from the
consumer's own `repo_root`, so a consumer can rewrite either file and the
supervisor will use the customized text for every subsequent run. This is
asserted by
`test_consumer_can_override_prompt_fragments` in
`automation/tests/test_boundroom_sync.py`, which writes sentinel
markers into both files and verifies they appear in the rendered prompt.

Because those fragments are first-time-only template entries, a placeholder rename in
this repository does **not** reach a consumer that already customized the file. The
supervisor now substitutes `__EXECUTION_CONSTRAINTS__` (previously
`__ACCEPTANCE_CHECKS__`). A consumer holding an older `slice.md` is refused until it renames
the placeholder in its own copy: `run_next` stops with `unknown_prompt_placeholder` before
it claims a slice, so the slice stays queued, and `--dry-run` reports the same error.

The consumer-side flow:

1. **Commit the override first.** The supervisor's dirty-tree check refuses
   to run when files outside the current slice's `allowed_paths` are dirty.
   A consumer who edits `automation/prompts/*.md` must `git add` and commit
   before running the supervisor; otherwise the run aborts with the existing
   `stop: repo is dirty outside the next slice scope` message.

2. **Overrides survive re-sync.** The manifest entries marked
   `template: true` (currently `automation/prompts/` and `automation/examples/`)
   are first-time-only: `Tools/boundroom-sync.sh`
   copies them when the destination file does not yet exist and otherwise
   leaves them alone. Consumer-added files in those directories also survive
   (those entries set `delete_stale: false`).
   `test_consumer_prompt_override_survives_resync` and
   `test_consumer_added_prompt_file_survives_resync` cover both cases.

3. **Upstream updates to template files don't auto-propagate.** Because the
   sync skips existing template files, an upstream improvement to
   `base.md` or `slice.md` does not reach a consumer who already has those
   files. Non-template entries (the supervisor, context builder, schemas,
   harness test, docs) continue to be authoritative on every sync.

   To deliberately re-baseline template files to the current upstream
   content, run:

   ```bash
   Tools/boundroom-sync.sh --sync --force-templates --target <consumer>
   ```

   `--force-templates` bypasses the first-time-only guard so all template
   entries are rewritten to source content, replacing any local
   customizations. The flag intentionally does NOT remove
   consumer-added files in template directories — those still survive
   because the manifest entries set `delete_stale: false`. This is
   asserted by `test_force_templates_overwrites_consumer_override` and
   `test_force_templates_preserves_consumer_added_files` in
   `automation/tests/test_boundroom_sync.py`.

4. **Synced tests don't depend on what the examples say.** A consumer's
   copy of `automation/examples/` may be older than Boundroom's or
   customized, so the synced tests read Boundroom's example queue and
   handoff from `automation/tests/fixtures/examples/`, which is synced as
   an ordinary file. The only thing they check about the consumer's own
   examples is that they still validate against the release's models,
   because a queue is started by copying them. In Boundroom,
   `automation/tests/test_examples.py`, which isn't synced, requires the
   fixtures to match the examples byte for byte.
   `test_11i_a_consumer_keeping_older_examples_passes_its_checks` syncs into
   a consumer that holds the examples of the commit Owlory pins
   (`b193297`), customized, and runs the synced tests there.

### Repository runner rules

The shipped `base.md` is generic: it names no consumer and no consumer's
paths. A repository writes its own layering and ownership rules in
`automation/runner-rules.md`. The supervisor adds that file's text to every
runner prompt, under a "Repository Rules" heading between `base.md` and the
slice brief, verbatim and without placeholder substitution.

No manifest entry ships that path, so a sync never writes, overwrites or
deletes it, with or without `--force-templates`. `test_runner_rules.py`
checks that, and fails if a shipped prompt names a consumer.

The file is optional. The supervisor refuses to start the runner, with a
configuration error, when the file is a symlink or a directory, isn't UTF-8,
or is larger than 32 KiB. Commit it like any other change: an uncommitted
rules file makes the tree dirty outside the slice's scope. The rules never
widen `allowed_paths`, the required validations, the diff budget or the stop
conditions, and the prompt says so.

### What the smoke test does not prove

- That any specific external repository has actually adopted the package.
- That Make targets, hooks, or prompt fragments composed into a real consumer
  Makefile produce a working CI integration.
- That the reusable supervisor handles consumer-side prompts or LLM
  invocations end-to-end. The smoke proof is limited to `--dry-run` slice
  selection.

## Next Slice Boundary

Consumer adoption proof is complete at the smoke level and the common failure
modes a consumer encounters now exit with friendly `stop:` + `hint:` messages.
The next implementation boundaries (not queued by this slice) are a real
third-party consumer migration when a specific repository is named, prompt
fragment override portability proof, and a consumer Makefile / hooks / CI
smoke.
