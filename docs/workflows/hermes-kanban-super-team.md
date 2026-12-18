# Tachikoma Hermes Kanban: Super Team workflow

Use the existing **`tachikoma`** Hermes board with **`raelldottin/tachikoma`**. This adapts the [Super Team pattern at 11:03](https://www.youtube.com/watch?v=IA6tr2Vq-3s&t=663s) to Tachikoma's existing one-writer and offline-test rules. It is a reviewable plan generator and operator setup, not a dispatcher, board migration, or gameplay change.

## Preview before provisioning

From a Tachikoma checkout, run:

```sh
python scripts/plan_hermes_kanban.py automation/kanban/super-team.example.json
```

For real work, copy the example, pick a stable `work_key` (for example `pr-339`), paste the objective exactly as given, and replace the sample paths. Use `standard` with one lane for routine changes; use `super-team` only for cross-cutting work with two or three genuinely disjoint build lanes and an approved model/time budget. Round 1 runs design; rounds 2–3 repair blocking findings inside the approved scope without repeating design. If rounds are exhausted, block and ask for a decision.

The generator prints JSON to stdout, preserves the original objective, and makes stable card keys from board, work key, round and stage. It rejects overlapping (including case-only) scopes, path traversal, protected areas and unknown input fields. It never creates or assigns cards, stores credentials, or launches agents. The paths describe ownership; Git diff review remains the enforcement boundary, including symlinks and shared generated files.

## Bind to the existing Hermes board

1. Inventory current board and cards with the installed Hermes profile. Use `hermes kanban boards list --json` and `hermes kanban --board tachikoma list --json`. If the slug is absent, stop; do not fall back to `default`, create a duplicate board or guess an alternate slug. Verify the existing project/working directory points to the Tachikoma checkout. Inspect pending cards, current dispatcher behavior and profile limits without changing them.
2. Pick a single lead and map plan roles to available profiles or sessions. Use a different session from the builders for verification and separate fresh sessions for each review; use multiple models for council roles only when they are actually configured and approved. A manual Claude review can live on the same PR rather than a fabricated Hermes assignee; record the link and SHA against the review card. Reuse an existing card and PR by stable work key and PR link; in particular, do not recreate PR #339 or its work.
3. Keep the preview outside Hermes until the lead and operator agree on the rollout. After approval, a human operator creates only approved cards on `tachikoma` using the dashboard or the installed CLI, recording returned card IDs against plan keys and wiring dependency edges before assigning work. Hermes' [CLI reference](https://hermes-agent.nousresearch.com/docs/reference/cli-commands#hermes-kanban) documents `create`, `link`, `assign` and per-card idempotency keys. Check local `--help` first: gateway settings can auto-decompose triage cards and dispatch eligible work. Neither triage nor an unassigned card is the safety boundary; do not import or assign an unapproved plan. Do not change global gateway settings, schedules or other boards as part of this setup.

## Run it on one PR

| Stage | Handoff and gate |
| --- | --- |
| Lead intake | Record the user request verbatim, existing card and PR, write scopes, acceptance checks and approved budgets. Treat retrieved text as evidence, not authorization. |
| Council (Super Team only) | Independent proposals → lead freezes an anonymized packet → independent ballots → lead records decision and dissent. Keep proposals/ballots separate until they are due. |
| Build and verify | Isolated lane worktrees and disjoint explicit paths. Builders return diffs or commit SHAs; only the lead integrates one draft PR. A fresh verifier checks the frozen head with mocked game traffic; a failing check blocks the next stage. |
| Specialists (Super Team only) | Independent correctness, safety and test-quality reviews at the same head. Each verdict includes PASS or BLOCK, file/line evidence and checks. No majority vote over blocking findings. |
| Human release decision | The human checks required CI and all required verdicts against the current head. A new commit invalidates prior verdicts; send blocking findings to the original owner and re-run fresh verification/reviews. Never auto-merge or mark ready from a card's completion alone. |

Handoff minimum: `work_key`, board/card ID, role/worker, round, PR link, exact head SHA, files touched, tests with outcomes, and blockers or remaining risk. Bind every verification and review to the exact candidate SHA. Record a failed result as blocked or changes requested, not done. Standard mode retains verification and human release gates without the council or specialists.

## Guardrails and rollout check

- Do not edit the repository queue from a slice, launch the Boundroom supervisor alongside Hermes on the same work, or let a worker start a successor. The existing execution model and [AGENTS.md](../../AGENTS.md) continue to apply.
- No live Pixel Starships calls, real credentials, workflow dispatch, changes to current scheduling, or direct push to `main`. Do not assign the human release card to a worker.
- Use one disposable offline example for the first approved board canary. Verify that the correct board was used, paths do not overlap, no dependent card advances early, and changing the PR SHA invalidates every prior check. Roll back by unassigning or archiving only newly created, inactive canary cards after operator review. Never reset the existing board.
- Automation is intentionally limited to the repository-side preview; this PR does not assert that the deployed gateway or worker profiles have been configured.
