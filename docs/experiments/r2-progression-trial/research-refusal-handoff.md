# SPEC-07 handoff: distinguish a lab-upgrade refusal from unknown research execution

**Status:** Implementation and offline regression tests needed. This draft is a handoff, not a fix or approval to run the live trial.

## Evidence

- [Run #34, after #337](https://github.com/raelldottin/tachikoma/actions/runs/47526093706): the snapshot and dry run passed. The live login was throttled, then recovered after one 60-second cooldown. The fleet tried `add_research` once and stopped: “ambiguous response; research 3 not started.” Zero actions were verified. The logs do not show an explicit token-authorization failure or the raw research refusal.
- [Run #30](https://github.com/raelldottin/tachikoma/actions/runs/46456497326) and [run #31](https://github.com/raelldottin/tachikoma/actions/runs/46765175938) stopped on the same ambiguous research result. [Runs #32](https://github.com/raelldottin/tachikoma/actions/runs/47032955983) and [#33](https://github.com/raelldottin/tachikoma/actions/runs/47274078450) stopped at login instead.
- **Leading hypothesis, not confirmed from the live response:** [`Client.addResearch`](https://github.com/raelldottin/tachikoma/blob/bacaa2791ac85554252a1ff671b2f6f414d6deab/sdk/client.py#L2769-L2778) returns the sentinel `LAB_UPGRADE_REQUIRED` for a known lab refusal. Legacy `upgradeResearches()` handles it explicitly. The [fleet catalog](https://github.com/raelldottin/tachikoma/blob/bacaa2791ac85554252a1ff671b2f6f414d6deab/sdk/actions/catalog.py#L1166-L1167) calls `addResearch` directly. The [runner](https://github.com/raelldottin/tachikoma/blob/bacaa2791ac85554252a1ff671b2f6f414d6deab/sdk/execution/runner.py#L340-L374) treats an unrecognized return plus no observed effect as unknown. Reproduce this offline before changing code.

## Acceptance

1. Write a failing offline regression using the real `addResearch` client method with a mocked server response containing “Please upgrade your lab room.” Exercise the fleet execution path with synthetic fixtures, send one research request, and observe that the research has not started.
2. Carry the explicit lab refusal through fleet execution as a definite, non-success outcome with a scrubbed reason. It must not be recorded as verified or as an ambiguous write when the refusal and the after-snapshot agree. Verify the journal and fleet stop/continue decision under existing policy. Do not add lab-upgrade prioritization or new authorized actions.
3. Keep genuinely ambiguous writes fail-closed: a request exception/timeout, unrecognized response, or failed follow-up read must not become a safe refusal or cause a new replay. Add a contrasting regression and check that a verified research start and the legacy handler still work. Do not loosen the existing safeguards if the evidence is contradictory.
4. Run the focused regressions and the full mocked suite. Demonstrate that at least one targeted regression fails on the pre-fix code and passes with the fix. Include the exact head SHA, results, and any uncertainty about the live response in the PR.

## Ownership and limits

- Hermes Kanban: assign one lead worker as the only writer on this branch. Other workers can validate in separate worktrees. Post the card ID and review-ready SHA in this PR. Claude can review that exact SHA independently; use this PR for findings and fix-ups.
- Read `AGENTS.md` and respect the repo's slice boundaries. [#335](https://github.com/raelldottin/tachikoma/pull/335) covers legacy lab-first room ordering; do not duplicate it. If it advances, check compatibility offline.
- Leave #337’s cooldown, workflows, trial schedule, credentials, and auth/replay behavior unchanged. No live account access, workflow dispatch or rerun, force-push, or merge.

## Offline result

- `add_research` now carries a per-spec `definite_refusals` mapping: `Client.addResearch`'s `LAB_UPGRADE_REQUIRED` sentinel maps to the scrubbed journal reason `server refused: lab upgrade required`.
- The runner records that known refusal as `not-observed` with `response_ok=false` only when the after-snapshot also shows no research started. The scheduler then continues under the existing not-observed policy. A refusal followed by a failed follow-up read stays `unknown` and blocks replay.
- Timeout, unrecognized reply, and failed after-snapshot remain `unknown`; a second non-idempotent attempt raises `UncertainPriorAttemptError` without another request. Verified research starts and the legacy `addResearch` lab-skip path are unchanged.
- Pre-fix regression evidence: `tests.test_fleet_research_refusal` failed with `('unknown', True, None, None)` where `('not-observed', True, False, None)` was required. After the fix the focused modules pass 56/56 and `make test` passes 3686 tests (1 skipped). `scripts/ci.py lint`, `scripts/ci.py repository`, and `git diff --check` pass.
- Remaining risk: the live run #34 response was not directly observed, so the lab refusal remains the leading hypothesis; this change is verified only against the mocked explicit refusal. The exact review-ready head SHA is posted on PR #339.
