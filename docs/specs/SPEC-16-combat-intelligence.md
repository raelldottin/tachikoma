# SPEC-16: Combat intelligence — decision-support engine

**Status:** Approved
**Release:** R3 (PvP automation engine)
**Owner gate:** COMBAT-GATE-00 (approved 2026-12-09; implementation cards may proceed)
**Depends on:** SPEC-01, SPEC-02, SPEC-04, SPEC-05
**Implements roadmap item:** "Build a combat policy layer that evaluates ship configurations, native room/crew AI, power allocation, targeting, repair support, boarding and match preparation." ([PRODUCT_ROADMAP.md](../PRODUCT_ROADMAP.md) §4, R3)

## Problem

The repository already contains combat-adjacent code, but it is scattered across `sdk/game_formulas.py`, `sdk/ship_layout.py`, `sdk/crew_leveling.py`, `sdk/pvp/*`, `sdk/state/*` and top-level shims. There is no canonical combat domain model, no evidence-tier propagation, and no versioned data boundary. Heuristic scores such as `native_weapon_targeting`, `native_repair_healing` and `boarding_anti_boarding` can be mistaken for measured DPS or battle outcomes. Reload and cooldown are known to be separate timers (V0.999.60), yet no data model enforces that separation, and community formulas still use reload alone. Missing values such as `min_trophies_for_hull` are represented as `None` in some places but could be defaulted to zero in a new engine. Duplicate `CrewMember` and `Room` definitions would let two representations drift. This spec defines a pure, offline, decision-support engine that makes those failure modes impossible by construction.

## Scope

- **In:** a pure `sdk/combat` package (domain, application, ports, adapters, reporting); canonical combat domain models; a calculator that wraps and sequences the existing formula modules; scenario profiles; structured fit validation; versioned, fingerprinted, immutable data snapshots behind a port; evidence-tier and unknown-data propagation; heuristic labeling; an import guard; migration adapters for the duplicate models; offline tests and reports.
- **Out:** battle execution, matchmaking, opponent selection, account mutation or control, network I/O, live game traffic, credential handling, combat simulation beyond documented future hooks, market/economy logic, caching/query registries unless a revisit trigger fires, event sourcing unless the owner confirms an audit need, and any redistribution of third-party or game assets.

## Requirements

- **S16-R1 (MUST)** `sdk/combat` must not import `sdk.client` or perform network I/O, filesystem writes, environment reads, clock reads, or random number generation outside injected dependencies. A CI import-guard test fails when any module under `sdk/combat` imports `sdk.client` or a network/time/random/env module directly.
- **S16-R2 (MUST)** One canonical set of combat domain models (`ShipLoadout`, `RoomLoadout`, `CrewAssignment`, `CombatScenario`, `CombatReport`, and the canonical `CrewMember`/`Room` replacements) lives in `sdk/combat/domain/models.py`. All combat calculations consume these models; legacy models are reached only through migration adapters at the boundary.
- **S16-R3 (MUST)** Every formula, data value, threshold and metric carries an `EvidenceTier` from `sdk.pvp.models` (`VERIFIED`, `CAPTURED`, `STATIC`, `COMMUNITY`, `UNKNOWN`). `CombatReport` carries `minimum_evidence_tier`, computed as the lowest tier among all inputs actually used, ordered `UNKNOWN < COMMUNITY < STATIC < CAPTURED < VERIFIED` (minimum by numeric rank). The ranking is implemented by `sdk.combat.compat.evidence.minimum_evidence_tier` (or an equivalent helper mapping each `EvidenceTier` to its rank). No value may be promoted to a higher tier without an owner-sanitized capture or official source citation.
- **S16-R4 (MUST)** Missing or unverified data is an explicit incomplete result. A metric whose required input is missing returns an `IncompleteMetric` (or an `IncompleteResult` for a whole calculation) containing the metric name, the missing inputs, and a reason. Its numeric `value` is absent or `None`, never `0`. It never returns `0`, `None`-coerced-to-zero, or a fabricated value. Dependent metrics are omitted and listed in `CombatReport.unknowns`.
- **S16-R5 (MUST)** Room reload time and room cooldown time are separate fields in `RoomLoadout`, in the snapshot schema, and in every persisted representation. No code path may collapse them into one timer. Any cadence, DPS or cycle time derived from reload alone is labeled `COMMUNITY` (with a heuristic warning recorded in `heuristic_labels`) and cannot be used as a verified optimization input.
- **S16-R6 (MUST)** Every `CombatReport` includes `ENGINE_VERSION`, `DATA_SNAPSHOT_ID`, `GAME_VERSION`, and `SCHEMA_VERSION`. A snapshot's fingerprint is the lowercase SHA-256 hex digest of the canonical JSON object containing exactly `data_version`, `engine_version`, `game_version` and `schema_version` (no whitespace, keys in stable alphabetical order). `DATA_SNAPSHOT_ID` is a distinct snapshot identifier and is not the fingerprint. A snapshot whose fingerprint does not match the expected fingerprint computed from those four version fields raises `DataFingerprintError` and is not used. There is no silent fallback to a stale or mismatched snapshot.
- **S16-R7 (MUST)** All domain and application functions are deterministic for identical inputs. Operation order is fixed and declared in code. A reproducibility test hashes a report and requires the same hash across repeated runs.
- **S16-R8 (MUST)** The domain depends only on three ports: `DataSource`, `CompatLedger`, and optional `ReportSink`. Adapters implement I/O, snapshot loading, compatibility-ledger access, and rendering. The domain must not reference concrete adapters.
- **S16-R9 (MUST)** The calculator reuses the existing base (`sdk.game_formulas`, `sdk.ship_layout`, `sdk.crew_leveling`, `sdk.pvp`, `sdk.compat`, `sdk.state`) by wrapping or sequencing it. It must not reimplement a formula that already exists unless the reimplementation is required to add units or evidence metadata, and any such reimplementation is recorded in the spec's open questions.
- **S16-R10 (MUST)** All scores produced by the existing PvP heuristic functions remain labeled as heuristic coverage scores. They must not be renamed, documented, or reported as measured DPS, damage, win probability, or battle outcome.
- **S16-R11 (MUST)** The engine keeps the project invariants: no battle execution, matchmaking or account control; no cross-account data mixing; secrets never reach reports, logs or error text; no Starbux spend or spend advice that assumes Starbux; non-idempotent outcomes are not retried; units are carried explicitly rather than implied.
- **S16-R12 (MUST)** Inputs are limited to repository-owned synthetic fixtures, owner-sanitized captures, cited official patch-note URLs with version and date, and original code. No third-party game data may be bulk-imported or scraped, and no GPL/LGPL code or assets may be vendored or adapted.
- **S16-R13 (SHOULD)** Scenario assumptions (enemy damage profile, armor, dodge, boarding pressure) are parameters of a `CombatScenario` profile rather than constants. Each report lists the assumptions it used.
- **S16-R14 (SHOULD)** Fit validation returns structured results naming the failing constraint (power, crew, room slot, adjacency, or unknown data) and the affected entity. A boolean pass/fail alone is insufficient.
- **S16-R15 (SHOULD)** Models and reports carry explicit units for time (seconds), distance (grid units), trophy counts, and any other numeric quantity whose unit is not self-evident.
- **S16-R16 (MAY)** An injectable cache decorator may be added at the application layer if measured recomputation cost justifies it. It must not change domain function signatures.
- **S16-R17 (MAY)** Fit-change provenance may be recorded at the application boundary, off by default, if the owner confirms an audit need. Full event sourcing is deferred.
- **S16-R18 (MUST)** After migration, no two definitions of `CrewMember` or `Room` remain in active use inside `sdk/combat`. Legacy `CrewMember` and `Room` definitions in `sdk/state` and `sdk/pvp` remain present but deprecated; they are reached only through migration adapters at the boundary. "Active use" means use inside `sdk/combat`; deletion of `sdk/state` or `sdk/pvp` models is not required. Deprecation of the legacy definitions is recorded in the compatibility ledger with the owning slice.
- **S16-R19 (MUST)** Canonical combat models and ports reject secret-shaped keys fail-closed, reusing the policy of `sdk.pvp.models.reject_secret_keys` (or an equivalent helper) against any payload they accept or serialize. A payload containing a forbidden secret key raises rather than being stored, logged or reported.

## Interfaces

- Package layout (P-001 basis):
  - `sdk/combat/domain/models.py` — canonical models and value objects.
  - `sdk/combat/domain/errors.py` — `IncompleteMetric`, `IncompleteResult`, `DataFingerprintError`, validation errors.
  - `sdk/combat/domain/metrics.py` — pure metric functions.
  - `sdk/combat/application/calculate_combat.py` — use case orchestrating a scenario.
  - `sdk/combat/application/validate_fit.py` — structured fit validation.
  - `sdk/combat/ports/data_source.py`, `compat_ledger.py`, `report_sink.py` — port interfaces.
  - `sdk/combat/adapters/static_snapshot_loader.py` — immutable, content-addressed snapshot loader.
  - `sdk/combat/adapters/compat_ledger_adapter.py` — `sdk.compat` integration.
  - `sdk/combat/adapters/report_renderer.py` — rendering behind `ReportSink`.
  - `sdk/combat/reporting/combat_report.py` — `CombatReport` with `unknowns`, `assumptions`, `reasons`.
  - `sdk/combat/compat/evidence.py` — `sdk.pvp.models.EvidenceTier` integration and `minimum_evidence_tier`.
- Data shapes:
  - `RoomLoadout`: room design id, level, reload time (seconds), cooldown time (seconds), volley, shot delay (seconds), power draw, crew slots, and any measured/verified fields with their tier.
  - `CombatReport`: `engine_version`, `data_snapshot_id`, `game_version`, `schema_version`, metrics (each with value, unit, tier, or `IncompleteMetric`), `unknowns`, `assumptions`, `reasons`, `minimum_evidence_tier`, `heuristic_labels`.
  - `CombatScenario`: target profile, damage/defense assumptions, boarding pressure, and which metrics are requested.
- Reuse: `sdk.game_formulas`, `sdk.ship_layout`, `sdk.crew_leveling`, `sdk.pvp.*`, `sdk.compat.*`, `sdk.state.*`. Migration adapters convert `sdk.state.snapshot.CrewMember`/`Room` and `sdk.pvp.models.CrewMember`/`CombatRoom` to the canonical models at the boundary.
- Error types: `DataFingerprintError`, `IncompleteMetric`, `IncompleteResult`, `FitValidationError` (structured), `CombatImportError` (import guard).
- Tests cite requirements as `# Verifies: S16-Rk`.

## Safety invariants

This spec keeps each project invariant as follows:

- **API success is not verification:** combat reports are computed from declared inputs and snapshots; no HTTP response is treated as a game outcome. Live verification, if any, is recorded separately under `docs/experiments/`.
- **Unobserved is `None`, never 0:** missing inputs produce `IncompleteMetric`/`IncompleteResult`, never zero. `min_trophies_for_hull` remains `UNKNOWN` until captured.
- **Accounts never mix:** all models, snapshots, reports and fixtures are account- or scenario-scoped; cross-account data is a validation error.
- **Secrets never leak:** reports, logs and fixtures contain no credentials, tokens, device keys, player identifiers or raw payloads.
- **No Starbux spend in fleet runs:** the engine gives no spend advice that assumes Starbux and performs no purchases.
- **No retry after an uncertain outcome:** the engine is pure and stateless; it does not execute or retry anything.
- **Reload ≠ cooldown:** both are separate fields and are never collapsed.
- **Heuristics are not DPS:** coverage scores are labeled and never presented as measured combat outcomes.
- **Licensing:** only synthetic fixtures, sanitized captures, cited official URLs and original code; no GPL/LGPL code or assets.
- **Fair play:** decision support only. No battle execution, matchmaking, account control or automation of gameplay.

## Acceptance criteria

| Id | Proves | Kind | Criterion |
| --- | --- | --- | --- |
| S16-AC1 | S16-R1, S16-R8 | offline | Given the test suite runs with network blocked, when any module under `sdk/combat` is imported, then no `sdk.client`, `requests`, `urllib`, `socket`, `time` or `random` import is present and no module accesses `os.environ` (i.e. no `os` import combined with `.environ` attribute access); a synthetic forbidden import or `os.environ` access fails the guard with the file and line. |
| S16-AC2 | S16-R2, S16-R18 | offline | Given the canonical models, when a fit is constructed, then one `CrewMember` and one `Room` definition are used throughout `sdk/combat`; legacy definitions are reachable only through named migration adapters, and a test fails if a second definition is imported into the package. |
| S16-AC3 | S16-R3, S16-R4 | offline | Given a scenario with one missing required input, when calculation runs, then the affected metric is `IncompleteMetric` with its name and missing inputs, `minimum_evidence_tier` is `UNKNOWN`, and no numeric value is returned for that metric. |
| S16-AC4 | S16-R5 | offline | Given a room with reload 5.0 s and cooldown 1.0 s, when a report is produced, then both fields appear unchanged; a cadence derived from reload alone is labeled `COMMUNITY` (heuristic warning in `heuristic_labels`) and is absent from `minimum_evidence_tier` inputs. |
| S16-AC5 | S16-R6 | offline | Given two snapshots whose lowercase SHA-256 fingerprints (over canonical JSON of `data_version`, `engine_version`, `game_version`, `schema_version`) differ, when the loader is asked for the expected fingerprint, then the mismatched snapshot raises `DataFingerprintError` and is not used; a matching snapshot loads, its four version fields appear in the report, and `DATA_SNAPSHOT_ID` remains distinct from the fingerprint. |
| S16-AC6 | S16-R7 | offline | Given identical inputs run twice, when both reports are hashed, then the hashes are equal. |
| S16-AC7 | S16-R9, S16-R10 | offline | Given a scenario using existing formula modules, when the calculator runs, then it delegates to `sdk.game_formulas`, `sdk.ship_layout`, `sdk.crew_leveling` and/or `sdk.pvp` rather than duplicating them, and every heuristic score in the report carries a heuristic label. |
| S16-AC8 | S16-R11, S16-R12 | offline | Given the test fixtures, when all combat tests run, then they use only synthetic or sanitized fixtures, make no network calls, and reports contain no secret-shaped strings. |
| S16-AC9 | S16-R13, S16-R14 | offline | Given two different `CombatScenario` profiles, when calculation runs, then the reports differ in at least one metric or assumption; given an overloaded fit, validation returns a structured error naming the constraint and entity. |
| S16-AC10 | S16-R15 | offline | Given any report, when it is serialized, then every time, distance and trophy quantity carries an explicit unit label. |
| S16-AC11 | S16-R3, S16-R4 | live | Given an owner-sanitized capture, when a snapshot is built, then observed fields receive at most `CAPTURED` and unobserved fields remain `UNKNOWN`; no field is promoted to `VERIFIED` without an official source citation. |
| S16-AC12 | S16-R18 | offline | Given the migration adapters, when legacy models are converted, then the conversion is lossless for fields present in both models and lossy fields are listed in `CombatReport.reasons` (lossy-field reasons flow from the migration adapter through the calculator into the report, even when the adapter runs outside a report context). |
| S16-AC13 | S16-R16 | offline | Given an optional cache decorator is enabled at the application layer, when calculation runs, then domain function signatures and results are unchanged; disabling it yields identical reports. |
| S16-AC14 | S16-R17 | offline | Given provenance recording is disabled (default), when calculation runs, then no provenance file or log entry is produced; enabling it records only fit-level changes without altering the report's metrics. |
| S16-AC15 | S16-R19 | offline | Given a canonical combat model or port payload containing a secret-shaped key (e.g. `token`, `password`, `device_key`), when it is validated or serialized, then it raises fail-closed (reusing `sdk.pvp.models.reject_secret_keys` or an equivalent helper) and no secret value appears in the resulting report, log or error text beyond the key name. |

## Test plan

- `tests/test_combat_import_guard.py` — import guard and purity (S16-R1).
- `tests/test_combat_models.py` — canonical models, units, scenario profiles (S16-R2, R13, R15).
- `tests/test_combat_evidence.py` — tier propagation, unknown data, minimum tier (S16-R3, R4).
- `tests/test_combat_versioning.py` — version fields, fingerprint mismatch (S16-R6).
- `tests/test_combat_determinism.py` — reproducibility hash (S16-R7).
- `tests/test_combat_calculator.py` — delegation to existing modules, heuristic labeling (S16-R9, R10).
- `tests/test_combat_validation.py` — structured fit validation (S16-R14).
- `tests/test_combat_migration.py` — legacy model conversion (S16-R18).
- `tests/test_combat_licensing.py` — fixture and license hygiene (S16-R12).
- `tests/test_combat_secret_rejection.py` — secret-shaped keys rejected fail-closed (S16-R19).
- Fixtures: synthetic only, under `tests/fixtures/combat/`; sanitized captures only through the owner-reviewed flow. Sockets blocked in CI.
- Every test that proves a requirement carries `# Verifies: S16-Rk`. Ranges are not used in citations.
- Live acceptance (S16-AC11) runs under an owner authorization and is recorded in `docs/experiments/`.

## Slices

| Slice id | Requirements | Files | Kind |
| --- | --- | --- | --- |
| `combat-import-guard` | S16-R1 | `scripts/combat_import_guard.py`, `tests/test_combat_import_guard.py` | agent |
| `combat-domain-models` | S16-R2, S16-R4, S16-R5, S16-R13, S16-R15, S16-R18, S16-R19 | `sdk/combat/domain/models.py`, `sdk/combat/domain/errors.py`, `tests/test_combat_models.py`, `tests/test_combat_migration.py`, `tests/test_combat_secret_rejection.py` | agent |
| `combat-ports` | S16-R8 | `sdk/combat/ports/data_source.py`, `sdk/combat/ports/compat_ledger.py`, `sdk/combat/ports/report_sink.py`, `tests/test_combat_ports.py` | agent |
| `combat-calculator` | S16-R3, S16-R7, S16-R9, S16-R10, S16-R14 | `sdk/combat/domain/metrics.py`, `sdk/combat/application/calculate_combat.py`, `sdk/combat/application/validate_fit.py`, `tests/test_combat_calculator.py`, `tests/test_combat_validation.py`, `tests/test_combat_evidence.py`, `tests/test_combat_determinism.py` | agent |
| `combat-snapshot-loader` | S16-R3, S16-R5, S16-R6 | `sdk/combat/adapters/static_snapshot_loader.py`, `sdk/combat/data/`, `tests/test_combat_versioning.py` | agent |
| `combat-reporting` | S16-R3, S16-R6, S16-R13, S16-R15 | `sdk/combat/reporting/combat_report.py`, `sdk/combat/adapters/report_renderer.py`, `tests/test_combat_report.py` | agent |
| `combat-compat` | S16-R3, S16-R9, S16-R11, S16-R18 | `sdk/combat/compat/evidence.py`, `sdk/combat/adapters/compat_ledger_adapter.py`, `tests/test_combat_compat.py` | agent |
| `combat-migration-adapters` | S16-R2, S16-R18 | `sdk/combat/adapters/legacy_model_adapter.py`, `tests/test_combat_migration.py` | agent |
| `combat-licensing-review` | S16-R12 | `docs/specs/SPEC-16-combat-intelligence.md` (this spec), review notes in scratch | reviewer |
| `combat-live-evidence` | S16-AC11 | Owner-sanitized captures, `docs/experiments/` | owner |

Implementation cards are provisioned only after COMBAT-GATE-00. No production code is written by this spec.

## Owner decisions

| Id | Question | Needed before | Safe default |
| --- | --- | --- | --- |
| S16-Q1 | Reuse the `SPEC-16` identifier (per the SPEC-15 collision noted in `automation/queue/slices.json`) or direct `SPEC-15` reuse? | Draft approval | `SPEC-16-combat-intelligence.md`, per the risk-register default, unless the owner directs `SPEC-15` reuse. |
| S16-Q2 | Approve P-001 (layered hexagonal pure core) as the basis for `sdk/combat`? | Implementation | P-001 proposed from COMBAT-006 (architecture selection); owner approval pending COMBAT-GATE-00. No ADR-COMBAT-001 exists in the repository. |
| S16-Q3 | Which game version and snapshot source is authoritative for the first snapshot? | Snapshot loader slice | V1.0 (2026-11-12) patch notes plus owner-sanitized captures; every unobserved field stays `UNKNOWN`. |
| S16-Q4 | May community formulas be used as hypotheses in reports and planning? | Calculator slice | Yes, only when labeled `COMMUNITY` (with a heuristic warning in `heuristic_labels` where applicable); never promoted to `VERIFIED` without a capture. |
| S16-Q5 | Is combat simulation in scope for the MVP? | Calculator slice | No. Simulation hooks may be declared, but no battle outcome simulation ships until formulas are verified. |
| S16-Q6 | Should fit-change provenance be recorded? | Reporting slice | Off by default; enable only on owner request. |
| S16-Q7 | Confirm the reload/cooldown effective fire interval (`max`, sum, or state machine) before any cadence metric is published? | Reporting slice | No cadence metric is published; interval remains an open measurement task. |

## Evidence

No live evidence yet (Status: Draft).

Live acceptance (S16-AC11) requires an owner-authorized, sanitized capture and a citation of the official source version. Offline acceptance is verified by `scripts/spec_trace.py` and the listed test modules. Reports produced during live runs are stored under `docs/experiments/` with account alias, game version, date and command.

## Open questions and risks

Unresolved items that must not be treated as verified:

1. Effective fire interval for rooms with both reload and cooldown (Ion Cannon, EMP Cannon, Railgun, Torpedo Launcher, Missile Pod, Teleport, hangars) — official notes do not define the interaction (conflict C1).
2. Armor counts and max armor level at hull 13–14 (conflict C6).
3. Room unlock levels by hull 1–14 (community tables only).
4. Duplicate keys in `sdk/crew_leveling.py` gas/XP tables (levels 9, 17).
5. Native AI condition/action availability by Python level and hull.
6. AP damage behavior on a destroyed room (conflict C7).
7. `pssapi.py` endpoint compatibility with V1.0 (version lag).
8. Fandom formula tail sections not fully captured (page truncated).
9. Whether community DPS tables are salvageable after cooldown separation (likely not without re-measurement).
10. Any formula reimplementation required to add units or evidence metadata (S16-R9) must be recorded here with its reason and owning slice before implementation.

High-severity risks from the COMBAT-006 risk register that this spec must keep as acceptance criteria: R-002 (domain purity), R-003 (missing data), R-004 (reload/cooldown collapse), R-005 (tier inflation), R-009 (unknown hull thresholds). All are reflected above. Deferred capabilities (attribute pipeline, caching, event sourcing) retain their revisit triggers and require an ADR update before adoption.