<!---
This file is auto-generate by a github hook please modify README.template if you don't want to loose your work
-->
# //github.com/raelldottin/tachikoma 1.1.7-525
[![Daily Automated Actions](https://github.com/raelldottin/tachikoma/actions/workflows/daily-run.yml/badge.svg?event=schedule)](https://github.com/raelldottin/tachikoma/actions/workflows/daily-run.yml)

# Tachikoma - Pixel Starships Automation

This repository contains scripts and resources for automating tasks in the mobile game Pixel Starships. The project is built around a Python script `run.py` which interacts with various game elements to perform a series of automated tasks. It's designed to help players manage routine activities in the game more efficiently.

## Product roadmap

See the [Tachikoma Product Roadmap](docs/PRODUCT_ROADMAP.md) for the November 2026–June 2027 full-gameplay automation research program (R0–R6): account state, progression, PvP, economy, multi-account orchestration and adaptive optimization, each measured against manual play. The [capability inventory](docs/baseline/capability-inventory.md) records what the code does today and how strong the evidence is.

## GitHub validation and releases

Pull requests and merge queues run **Blocking CI**, ending in one
`CI required` result. Pushes to `main` run the broader Python/platform
matrix. Version tags such as `1.2.3` or `v1.2.3` validate the tagged source
and prepare a draft GitHub release with a reproducible source archive and
SHA-256 checksums. These validation workflows use mocked game traffic.

Mutation testing: `make mutation` mutates each module listed in
`automation/mutation/config.json` (or one module, `make mutation
TARGET=sdk/crew_leveling.py`) inside a temporary copy, runs only its mapped
tests, and fails below the module's recorded minimum score. A target can
limit mutation to some functions (`"functions": ["Class.method"]`), choose
operators (`"operators"`, or `--operators`, including the opt-in `arithmetic`
and `minmax`), and gate a glob such as `sdk/training/**/*.py` on its combined
score (`"aggregate": true`). `TARGET` can also name a configured glob, which
runs the whole glob; naming one file of an aggregate glob reports that file
without gating it (run the glob to gate). A file in a glob with nothing to
mutate, such as an empty `__init__.py`, is reported as skipped. A passing
score at least two points above its minimum prints a `ratchet:` line naming
the new floor to record, unless the run used `--only`, `--operators`,
`--tests`, `--min-score` or `--timeout`, and `--summary PATH` appends a
Markdown report that lists the operators used. An `--only` run is not gated
unless `--min-score` is given. Each mutant run times out after five times the
baseline test time multiplied by the number of parallel runs (`--jobs`), at
least 10 seconds, unless the config or `--timeout` sets it. Blocking CI (the
`run-mutation` input of `python-tests.yml`) runs two mutation jobs. The
`mutation-gate` job runs the `sdk/training/` targets (`python scripts/ci.py
mutation-config --blocking` prints them): a target below its minimum score, or
a config, baseline or harness error, fails `CI required`, and `scripts/ci.py`
refuses a config that drops one of the four training targets or stops running
`tests.test_training_planner` and `tests.test_training_parse` for it, or in
which any `sdk/training/` target, one of the four or a new one, lists no
tests, narrows itself with `functions` or `operators`, sets its `timeout`, or
sets its minimum below 0.90; target paths must be written in canonical form
and no glob target may reach `sdk/training/`. The advisory job runs every other target (`--advisory`)
without blocking merges. Each job reports its scores in the job summary and
uploads its JSON report (`mutation-gate.json`, `mutation.json`) as an artifact;
post-merge and release runs skip both.

See [.github/workflows/README.md](.github/workflows/README.md) for the
check coverage, lint and hollow-test baselines, local commands, and
branch-protection setup.

## Repository Contents

- `.dockerignore`, `.gitignore`: Ignore files.
- `.githooks/`: Custom Git hooks for the repository.
- `.github/`: GitHub Actions workflow `daily-run.yml` (runs 3×/day at 00:00, 08:00, 16:00 UTC). Every account runs at the same time, each in its own matrix leg (`fail-fast: false`, so one account's failure never stops another), and journals crew training to `account-N.jsonl` (see [Training journal](#training-journal)). Once every leg has finished, a `training-report` job, which is given no secrets, merges the legs' journals, lists them and writes the training report to the job summary, and uploads the journals and the report as the `training-report-<run id>-<attempt>` artifact, kept 14 days. An account that failed at login still leaves its empty journal; one skipped through `LEGACY_RUN_SKIP` leaves none. It shares the concurrency group `live-trial` with `live-trial.yml` and `live-trial-schedule.yml`, so it never runs at the same time as the pss5 trial workflows (SPEC-06 S06-R6).
- `.python-version`: Version-specific configurations.
- `LICENSE`: The license file.
- `README.md`: This readme file.
- `README.template`: Template for generating README files.
- `conf.py`, `index.rst`, `make.bat`: Sphinx documentation configurations.
- `pylintrc`: Configuration file for Python linter Pylint.
- `requirements.txt`: Required Python packages for the project.
- `run.py`: Main Python script to automate tasks in Pixel Starships.
- `sdk/`: Python package containing modules like `client`, `device`, `crew_leveling`, `security`, etc.
- `tests/`: Unit tests covering battle flow, security checksums, crew leveling, and PvP battles.

## run.py

`run.py` is the core script of this repository. It automates various tasks in Pixel Starships, such as resource collection, crew management, and more. The script provides a CLI for easy interaction and is configurable to either run as a guest or with user credentials.

### Key Features:

- Automated collection of resources and rewards.
- Crew and room upgrades management.
- Research in every construction slot left free: 2 slots plus one per completed Advanced Engineering course ("Advanced Engineering", "Advanced Engineering Lv2", "Advanced Engineering Lv3"), shared with room and ship upgrades, research never taking the last slot, one course per research line (see [docs/baseline/progression-policy.md](docs/baseline/progression-policy.md#construction-slots-daily-run)).
- Boost-gauge speedups for research, room upgrades and ship upgrades, one per run.
- Marketplace and messages handling.
- Optional email logging for monitoring script activities.
- End-to-end ship battle flow (CreateBattle9 → AcceptBattle5 → FinaliseBattle15).
- Crew stat formula integration from the Crew Planning and Training Guide.

### Boost gauge

After `upgradeRooms`, the daily run spends the boost gauge on the items that are under way. `sdk/boost.py` reads the ship record from `GetShipByUserId` and lists the candidates in a fixed order:

1. Each upgrading room, in the ship record's order, by its `@RoomId` (`RoomService/SpeedUpRoomConstructionUsingBoostGauge`). Construction upgrades are boosted through the construction endpoint only.
2. Each research being researched, by its `@ResearchId` (`ResearchService/SpeedUpResearchUsingBoostGauge`). The research instance id is sent, never `@ResearchDesignId`. Research is boosted through the research endpoint only.
3. A ship upgrade, when `@UpgradeShipDesignId` is not `""` or `"0"`, by its `@ShipId` (`ShipService/SpeedUpShipConstructionUsingBoostGauge`). The live game uses this construction endpoint for ship upgrades too.

`Client.speedUpBoostGauge` tries the candidates in that order and keeps applying while the gauge holds more than five minutes: one boost applies at most 12 hours, so a large gauge is spent across several candidates. A successful or failed call moves on to the next candidate. The one exception is the server's errorCode 100 refusal, "Boost amount has to be at least 5 minutes.": the boosts are exhausted then, so no other candidate is tried for the rest of the run. A failed boost never fails the daily run, and the bot never spends starbux on a speedup.

### Dropship crew

After the daily reward, the daily run buys the crew the dropship sells for minerals that day (`LiveOps@CommonCrewId`), at most once a day. It never buys the hero crew sold for starbux. `sdk/dropship.py` decides, and nothing is sent unless:

- a crew is on sale, and the CommonCrew bit (2) of `User@DailyRewardStatus` is not set; that value is a bit mask (Box 1, CommonCrew 2, HeroCrew 4, then the cargo slots);
- the crew's `CharacterDesign@MineralCost` is a whole positive number and it has no gas price, since an unknown price is never treated as free;
- the account holds strictly more minerals than that price.

The purchase is `UserService/CollectDailyReward2?dailyRewardStatus=CommonCrew&argument=<CommonCrewId>`. The argument is assumed to be the crew id: no live capture of this purchase exists yet, and a wrong argument is refused without spending anything. A refusal is logged and never fails the run. The daily reward step reads the same bit mask, so the box counts as collected whenever its bit is set, even after the crew was bought.

### Expected refusals

Four known server refusals are logged at INFO, not ERROR, each with one line showing the login values `@DailyRewardStatus`, `@FreeStarbuxReceivedToday` and `@BoostAmount` (values only): `CollectDailyReward2` "You already collected this reward." (counted as collected), the boost errorCode 100 refusal above, `AddStarbux2` "An error occurred." (no re-login, and no more free-starbux grabs that run), and `CollectMarker2` "You must be at this star system to collect your marker." (see below). The boost refusal needs errorCode 100 as well as its endpoint and exact text; the other three are matched by endpoint and exact text, with any errorCode or none. Every other errorMessage is still logged at ERROR. A daily-reward reply whose text merely contains "You already collected this reward" still counts as collected; any other daily-reward error fails the run instead of being logged as collected.

### Galaxy markers and mining drones

- `collectAvailableMarkers` collects only the account's markers that are at the ship's current star system. A marker is the account's when it is an uncollected `UserMarker`; it is joined to its `StarSystemMarker` by `@StarSystemMarkerId`, which says where it is. The ship's star system comes from a fresh `GetShipByUserId`.
- Nothing is collected while the ship is travelling (its `@StarSystemArrivalDate` is in the future), when the ship's location cannot be read, or for a marker whose star system is missing or unclear. No live marker listing has been captured yet, so the marker's location is read defensively.
- Skipped markers produce one INFO summary line, not an error per marker. The bot does not travel to markers yet.
- `collectMiningDronesWithTravel` handles only the account's own mining drones: a `Mining` marker that is not in the account's `UserMarker` list is never travelled to or collected. It travels with `GoTo` and waits for the arrival for up to 300 s, checking every 15 s. The server's arrival date is compared in UTC, so the wait is the same on any host.
- `SpeedUpTravelling` is never called, because it may be a paid (starbux) rush.
- When the ship has not reached a drone in time, or a fresh `GetShipByUserId` does not show it at the drone's star system (and not travelling), that drone is not collected and drone travel stops for the run. A ship that is already travelling when the step starts, or whose location cannot be read, makes no drone trip or collection that run.

### Progression dry run

`--progression-dry-run` logs in, then makes only read-only calls to build an account snapshot and load room and research design data. It plans the day with the `baseline-v1` policy (research, room upgrades, daily reward; see [docs/baseline/progression-policy.md](docs/baseline/progression-policy.md)) and prints the planned actions and every rejected candidate with its reason. Each planned action is recorded as a dry-run event in a JSONL journal, then the script exits. Nothing in the account changes, and the normal daily automation does not run.

```bash
python run.py --login-email you@example.com --progression-dry-run --account-alias primary
```

- `--account-alias` (or `--account`, the same option) is the lowercase label written to the progression and training journals (default `primary`). E-mail addresses and display names are refused.
- `--progression-journal` sets the journal path. The default, `tachikoma-progression.log`, is covered by the repository's `*.log` ignore rule.

This command never executes. The only execute path is `--fleet-execute` (see [Fleet execute](#fleet-execute)); running it against a real account is each live trial's owner step.

### Training journal

`--training-journal-dir DIR` gives the daily run a crew-training journal. Before SMTP setup, device creation or login, `run.py` creates `DIR` and an empty `DIR/<alias>.jsonl` named after `--account-alias` (an existing journal is kept and appended to), then sets that journal and the alias on the client for crew training (`training_journal`, `training_account_alias`) just before `manageTraining` runs. The training executor writes its decision records into that journal; until it reads these attributes the journal stays empty and the daily report shows the empty report. The daily workflow passes `--account-alias account-N --training-journal-dir "$RUNNER_TEMP/tachikoma-training/journals"` for account N.

```bash
python run.py --login-email you@example.com --account-alias alpha --training-journal-dir ~/tachikoma-training
python run.py --report training --journal ~/tachikoma-training/alpha.jsonl
```

- The journal file is created even when nothing is journaled, so `--report training` on it prints the empty report instead of failing with "journal not found".
- An `--account-alias` that is not a lowercase alias (an e-mail address, capital letters, more than 64 characters), an empty `DIR`, or a directory or journal file that cannot be created, prints an error and exits with code 2 before any login. A refused alias is never repeated in the error.
- `*.jsonl` is not covered by the repository's ignore rules: choose a directory outside the checkout. The journal is redacted like every gameplay journal (`sdk/journal.py`).
- Without the flag the daily run is unchanged and nothing is set on the client. `--training-journal-dir` is refused with `--report`, `--progression-dry-run`, and the fleet, baseline and capture commands.

### Fleet dry run

`--fleet-dry-run` runs the progression dry run for every enabled account in an account registry (see [docs/baseline/fleet-accounts.md](docs/baseline/fleet-accounts.md)), prints one Markdown report, and exits. Each account logs in with its own credentials, reads room, research and hull designs and its snapshots with read-only calls, and journals its plan. There is no execute path: nothing in any account changes.

```bash
export PSS_ACCOUNT_1_EMAIL=... PSS_ACCOUNT_1_PASSWORD=...   # from your secret store, never a file in the repository
python run.py --fleet-dry-run --registry fleet.json
python run.py --fleet-dry-run --registry fleet.json --concurrent 2 --identity-salt-env TACHIKOMA_FLEET_SALT
```

- **Credentials.** Each profile's `credentials_secret` names environment variables in one of two forms: `<NAME>` holds the authentication string that `--auth-file` takes, or `<NAME>_EMAIL` and `<NAME>_PASSWORD` hold the e-mail and password that `--login-email` and `--password-file` take. With `credentials_secret` `PSS_ACCOUNT_1`, the daily workflow's `PSS_ACCOUNT_1_EMAIL` / `PSS_ACCOUNT_1_PASSWORD` secrets work as they are. An account whose variables are missing, incomplete, or set in both forms ends with `error` and the other accounts still run. The fleet run never reads or writes the `.device` file.
- **Prefer the auth-string form.** With no stored device, the e-mail form starts from a fresh device key on every run, so each run repeats a guest `DeviceLogin17` session and the `UserEmailPasswordAuthorize4` call, which is derived from static analysis and not verified against the live server. The accounts table notes every account that uses it.
- **Secrets.** Credential values, raw user ids, e-mail addresses and the salt are kept out of the printed report, the journals and the log. Error text loses the account's credential values (raw and URL-encoded; for an auth string, also each of its key, token and id fields; values under 4 characters only through the field rules), every URL query string, `userId`-style ids, ids and names in dumped payloads, and e-mail addresses. While the fleet runs, a filter on the log handlers applies the same scrubbing to every record, replaces the client's display-name prefix with `[account]`, and drops the client's info and debug lines (login banners carry player names). The filter is removed when the run ends.
- **Output.** An accounts table (status, planned actions, accepted game identity fingerprint, journal, and the reason or design-data note), then the fleet report and the alerts, as in `--report fleet`, with the isolation audit applied.
- `--fleet-journal-dir DIR` holds one `<alias>.log` journal per account (default `tachikoma-fleet-journals`, covered by the `*.log` ignore rule). Journals are appended to, so the report and alerts include earlier runs.
- **Dry-run stamp.** Each account's plan events are held until its dry run ends. When it ends `completed`, they are journaled with a stamp in `evidence`: `dry_run_policy` (the profile's policy id), `dry_run_registry` (the first 16 hex digits of the registry's SHA-256) and `dry_run_id`. Otherwise they are journaled as before, without a stamp. `--fleet-execute` requires this stamp.
- `--concurrent N` runs up to `N` accounts at once with the concurrent orchestrator. Without it, accounts run one at a time in alias order. Each account has its own HTTP session, but all accounts share the client's HTTP connection pool and its process-wide rate limit (30 `Client.request` calls a minute).
- `--identity-salt-env NAME` reads the game identity salt from that environment variable, so each account's logged-in game account is fingerprinted and checked against the registry's `expected_game_identity`. The salt is never printed. Without it, fingerprints are unknown and a profile that declares one ends with `error`.
- Hull designs come from the read-only `listAllDesigns4` call. The game server has deprecated it, so hull designs usually stay empty (only `hull-reserve-v1` reads them), and the accounts table says so.
- A missing or invalid registry, an unset or too short salt, or a journal directory that cannot be created prints an error and exits with code 2. Otherwise the command exits with 0, even when some accounts ended with `error`. `--fleet-dry-run` refuses the single-account login, SMTP, battle, progression and report flags.
- **training-v2** ([SPEC-14](docs/specs/SPEC-14-automated-crew-training.md)). An account with `policy_id` `training-v2` plans fleet-v1's actions first, then at most one `add_training`: the first repair, shields or weapons specialist (in that order) that can start a course now. Roles go to crew whose nine stats were all observed: as many distinct roles as the roster can fill, then the highest stat sum, ties to the lower instance id. Earlier planned spend, the reserves, the spend caps and `max_requests` count before the course price. It never plans `finish_training` or `use_consumable`, never moves crew and never spends a Prestige ingredient. Its snapshots also read the course and room designs (`listAllTrainingDesigns2`, `listRoomDesigns2`, read-only). Each skip is a `training <id>` (or `training <role>`) rejection with its code; `--crew-plan` shows the same decisions. Under `--fleet-execute --mode full` the authorization is applied before `max_requests`, so unauthorized fleet-v1 actions take no slot and no funds, and the start runs under the account's attempt store and lock (see "training-v2 starts" under the execute command). training-v1, baseline-v1 and fleet-v1 plan exactly as before.

### Crew plan

`--crew-plan` previews the training-v2 crew plan of every enabled registry account ([SPEC-14](docs/specs/SPEC-14-automated-crew-training.md), S14-R3) and exits. Each account logs in as `--fleet-dry-run` does (credentials from the environment, an ephemeral device, the same scrubbing), reads design data and one snapshot with read-only calls, and reads the Prestige recipes with `CharacterService/PrestigeCharacterTo` (read-only, no access token). It journals nothing, writes no file and never changes an account.

```bash
python run.py --crew-plan --registry fleet.json --identity-salt-env TACHIKOMA_FLEET_SALT
```

- **Same decisions as the dry run.** The lines come from the policy's own crew plan: the observations the planner used and its final decisions, after the catalog's `add_training` preconditions (a start that fails them shows as `skip training_in_progress`, the plan's `add_training <id>` rejection gives the reasons). So they agree with the `add_training` that `--fleet-dry-run` journals. The crew plan has no journal, so spend journaled earlier in the budget period is not counted, and each header says so; `max_actions` limits the requests as `max_requests` does. A failed recipe read logs a warning that names only the character design id and the error type.
- **Lines.** One header per account, then:

  | Line | Meaning |
  | --- | --- |
  | `Crew plan for account '<alias>' (training-v2, observed <UTC time>; spend journaled earlier this period is not counted)` | the snapshot's time |
  | `  facility <room id> <design name> level <n>: status <status>, training <running>/<capacity>` | every room of type `Training` the planner observed |
  | `  research <id>: <state>` | each research a course needs; `not started` when absent, `unknown` when research was not read |
  | `  crew <instance id> <role>: <course name>` | the one course the plan starts |
  | `  crew <instance id> <role>: skip <code>` | a role's crew that cannot start, with exactly one skip code |
  | `  crew <instance id> <role>: skip <code>, eligibility unknown` | the check named by the code could not be made: its data was not observed |
  | `  role <role>: skip role_uncovered` | no observed crew left for the role |
  | `  crew <instance id>: skip stats_unknown, eligibility unknown` | a crew member with a stat that was not observed: never given a role |
  | `  crew: not planned` | nothing was planned: the roster is unknown (crew section missing or partial) or a value could not be read; no facility or research lines follow |
  | `  prestige <target> <- <design> + <design>: missing <n>` | a recipe and the copies the roster lacks |
  | `  prestige <target>: recipes unavailable` or `: no recipe` | the recipe read failed, or returned none |

- **Roles.** Repair (`RepairImprovement`), shields (`ScienceImprovement`) and weapons (`WeaponImprovement`). The planner fills as many distinct roles as the roster can, then maximises the sum of the assigned stats; equal scores go to the lower character instance id, whatever order the server lists crew in. An observed 0 is a value; a missing stat is unknown, never 0.
- **Courses.** A role's course trains its stat, and is the lowest-id course that passes every check; otherwise the line shows the lowest-id course's first failed check. The crew checks come first, in this order: `stats_unknown` (a stat not observed), `training_in_progress` (running, or training unknown), `unclaimed_course`, `fatigued` (fatigue unknown or 100 and over), `tp_cap_reached` (the nine stats' sum at the design's TrainingCapacity, or the design or capacity unknown), `not_in_training_room` (the crew's room is unknown or not of type `Training`), `room_not_ready` (status unknown or other than `Normal`) and `room_capacity` (running sessions at the room's capacity, or either unknown). Then each course in that room: `not_in_training_room` (the course needs another room type), `room_level` (the course's level is a minimum), `research_unknown`, `research_missing`, `price_unavailable`, `price_malformed`, `premium_currency` (Starbux is never spent), `insufficient_funds` (a non-zero price above what is spendable above the reserve after earlier requests, or the balance unknown) and `cap_exceeded`. The plan adds `action_cap_reached` (a start already planned, or no request left), `role_uncovered` and `design_missing` (no observed course trains the stat, or the courses were not read). A course's required room type matches a room through its design name, ignoring case: training-v1's room names map Academy and Lunar College to academy and GYM and Galaxy Gym to gym, so a Lunar College satisfies a course that needs an Academy; a room name outside that list satisfies no course. Missing data always fails closed, and a skip caused by missing data ends `, eligibility unknown`. Earlier planned costs are read under every spelling the runner knows (`mineral`, `minerals`, `gas`, `starbux`, any case); an unknown cost kind plans no training.
- **Prestige.** Targets are the original named characters of training-v1's roles, resolved by character design name to design ids. Recipes are matched by crew design id, and a recipe that needs one design twice needs two crew of it. Crew that are training or hold an unclaimed course are not eligible ingredients; `eligibility unknown for <n>` counts missing copies that crew of unknown training state, or of unknown design (each filling at most one copy), could fill, and `missing unknown` means the roster was not completely observed. Nothing is ever prestiged.
- An account whose policy plans no crew roles gets one line saying so. A missing or invalid registry, or an unset or too short salt, prints an error and exits with code 2. Otherwise the exit code is 0 when every enabled account was planned, and 1 when any failed to log in or read, or its game identity was refused (`Crew plan for account '<alias>': error: <reason>`). `--crew-plan` takes only `--registry` and `--identity-salt-env`; it refuses every other fleet, baseline, capture, report, single-account login, battle, progression and SMTP flag, `--fleet-journal-dir` and `--concurrent`.

### Account baselines

`--baseline` records the starting state of every enabled account in an account registry ([SPEC-04](docs/specs/SPEC-04-account-baselines.md)): it logs each account in as `--fleet-dry-run` does, takes one snapshot with the snapshot provider's three read-only calls, writes one baseline file per alias, prints a summary, and exits. It reads no design data, plans nothing and has no execute path: nothing in any account changes.

```bash
python run.py --baseline --registry fleet.json --output baselines/
python run.py --baseline --registry fleet.json --output baselines/ --concurrent 2 \
  --identity-salt-env TACHIKOMA_FLEET_SALT --baseline-summary docs/experiments/baselines/README.md
```

- **Files.** Each account's snapshot is written to `--output DIR` as `<alias>-<UTC time>.json` in the [baseline format](docs/baseline/account-snapshot.md#baseline-files); unobserved values are `null`. A file that already exists for the same alias and UTC second is never overwritten: that account ends with `error` and the file is left as it was. Baseline files are kept private by default (SPEC-04, S04-Q2); only the summary table is meant to be committed.
- **Game version.** `game_version` comes from the server's latest-version setting, the `GetLatestVersion3` reply that login already reads, never the `ClientVersion` this build declares. The live server reports `RecommendedVersion` `1.0` and a `ServerSettingVersion` counter, so a version reads like `1.0+settings.<n>`: the counter is what changes when the game data does. When neither is present, `game_version` is `null`.
- **Accounts never mix.** With `--identity-salt-env NAME`, each file carries the game identity fingerprint, and an account whose fingerprint differs from its `expected_game_identity` or was already observed for another alias is `refused` and not written.
- **Output.** An accounts table (status `written`, `error`, `refused` or `disabled`, the file name, the game version and the reason or notes), then a summary table of every baseline file in `--output`: alias, observation time (UTC), game version, hull bracket (as in the PvP cohorts) and the sections that were not observed. A file there that is not a valid baseline is listed by name with the reason. `--baseline-summary PATH` also writes that table to `PATH`, after the secret scan.
- **Secrets.** The dry run's scrubbing applies to the log and to every printed reason, and each file passes the baseline secret scan before it is written.
- A missing or invalid registry, an unset or too short salt, or an output directory that cannot be created prints an error and exits with code 2. Otherwise the exit code is 0 when every enabled account was written, and 1 when any was not. `--concurrent N` works as in the dry run. `--baseline` refuses the other fleet, report, single-account login, battle, progression and SMTP flags, and `--fleet-journal-dir` (it writes no journal).

### Read captures

`--capture-reads` produces the sanitized captures [SPEC-03](docs/specs/SPEC-03-verified-profile-reads.md) needs (S03-R1) in one command, without anyone editing a response by hand. It logs each enabled registry account in as `--fleet-dry-run` does, then makes only read-only calls, sanitizes and scans every response, writes the clean ones and a manifest, and exits. Run it only on an owned test account.

```bash
python run.py --capture-reads --registry fleet.json --output captures/
python run.py --capture-reads --registry fleet.json --output captures/ --identity-salt-env TACHIKOMA_FLEET_SALT
```

- **Reads.** The profile (the `User` record login holds: trophies, starbux) and the `GetLatestVersion3` server settings come from login itself; then `getShipByUserId`, `listAllCharactersOfUser`, `listItemsOfAShip`, `findUserRanking` and `listPvPBattles2` (25 battles). All are `read-only` in the [capability inventory](docs/baseline/capability-inventory.md). No other call is made, and an expired session is reported as an error instead of logging in again.
- **Sanitizing.** Before anything is written, every value in a token, secret, password, checksum, e-mail or device key field becomes `***REDACTED***`; every `Id`, `AccountId` and `*UserId` value becomes `USER-A`, `USER-B`...; player, ship and alliance names become `PLAYER-A`, `SHIP-A`, `ALLIANCE-A`...; and any other value that `sdk/redaction.py`, the account's credential values or the S03-R2 scan would flag becomes `***REDACTED***`. Placeholders are stable per account (the account itself is `USER-A` and `PLAYER-A` in every file), so cross-references still line up. The sanitized text then gets the S03-R2 scan (`sdk/state/capture.py`, the same rules as `tests/test_profile_reads.py`); a response that does not scan clean, or is not well-formed XML, is withheld and only the rule and line are reported, never the value.
- **Files.** `--output DIR` must be new or empty and outside `tests/fixtures/`. Each clean response goes to `<alias>/<endpoint>.xml` (`.json` when it is not one XML document), and `manifest.json` records per alias and endpoint the status, the UTC time, the server's game version (as in `--baseline`), the sanitization steps applied, the scan result and a ready row for the [capture record](tests/fixtures/live_sanitized/README.md#record-of-captures). Files are never overwritten.
- **Review.** The command never writes into `tests/fixtures/`. The owner reviews each file (names the scan cannot recognise, and ids such as `ShipId` or `BattleId`), copies it into `tests/fixtures/live_sanitized/`, adds its row and runs the scan there.
- **Accounts never mix.** Each account has its own placeholders. With `--identity-salt-env NAME`, an account whose game identity differs from its `expected_game_identity` or was already observed for another alias is `refused` before any read.
- A missing or invalid registry, an unset or too short salt, or an output directory that is not empty, is inside `tests/fixtures/` or cannot be created prints an error and exits with code 2 before any login. Otherwise the exit code is 0 when every endpoint of every enabled account was written, and 1 when any was not. `--capture-reads` refuses every other fleet, baseline, report, single-account login, battle, progression and SMTP flag, and `--concurrent`.

### Fleet execute

`--fleet-execute` is the only command that changes an account ([SPEC-05](docs/specs/SPEC-05-live-execution-gate.md)). It runs the plan of every enabled registry account under an owner-written authorization file (format in [docs/baseline/fleet-accounts.md](docs/baseline/fleet-accounts.md#live-execution-authorization)), then prints the reconciliation and writes a run record. Never point it at an account the authorization does not name.

```bash
python run.py --fleet-dry-run --registry fleet.json --identity-salt-env TACHIKOMA_FLEET_SALT
python run.py --fleet-execute --registry fleet.json --authorization authorization.json \
  --identity-salt-env TACHIKOMA_FLEET_SALT --plan-only
python run.py --fleet-execute --registry fleet.json --authorization authorization.json \
  --identity-salt-env TACHIKOMA_FLEET_SALT --mode canary
```

- **Refused before any login** (exit code 2, every reason listed, no value repeated) when: the registry or the authorization is missing or invalid; the authorization does not cover the current time, the mode, or every enabled account (an enabled account it does not name refuses the whole run); `--identity-salt-env` is missing, unset or too short; an enabled profile has no `expected_game_identity`; an enabled account has no qualifying dry run (`--mode place` and `--mode upgrade-ship` need none: they check a fresh read of the ship); or the fleet stop file exists.
- **Dry run first.** Except in `--mode place` and `--mode upgrade-ship`, each enabled account needs a completed `--fleet-dry-run` in its journal from the last 24 hours, of the same registry and policy. The command reads the latest dry-run stamp in `<journal dir>/<alias>.log` and refuses when there is none, when its policy id or registry stamp differs from the current registry, or when it is older than 24 hours or dated in the future. Any registry change, including adding an `expected_game_identity`, needs a new dry run. A dry run whose plan was empty leaves no stamp.
- `--mode canary` (the default) executes at most one action per account: the first canary-safe action of its fresh plan that the authorization allows. A canary-safe action is safe to retry, costs nothing and has only an effect the run can reconcile; the catalog marks it explicitly, and today only `collect_all_resources` is, so a mining drone trip or a free starbux grab never runs as a canary. If there is none, the canary plans one `collect_all_resources` instead, when the authorization allows it and minerals or gas is observed, so the collection can be reconciled; otherwise the account executes nothing. A collection's journal evidence lists, per room design, the `CapacityUsed` before and after the call (from the ship records the snapshots already read, never room ids), with the design's name, room type, manufacture type and capacity, and notes when no room held anything before a `not-observed` collection. The fill is left unobserved when the ship's rooms were not read fresh on both sides. It never changes the reconciled outcome. `--mode full` executes the authorized part of the plan. Each mode must be listed in the authorization's `modes`.
- `--mode place` (SPEC-13) places one room and nothing else: `run.py --fleet-execute --registry PATH --authorization PATH --identity-salt-env NAME --mode place --place-room DESIGN@ROW,COLUMN` (or `DESIGN@first-free`). Exactly one account may be enabled, and the authorization must list `place` in `modes`, `place_room` in `actions`, and a `placements` entry for that account naming the same design and position (`{"room_design_id": 42, "position": "first-free"}` or `{"room_design_id": 42, "row": 1, "column": 1}`). No dry run is needed: the placement is checked against a fresh read of the ship. The room must fit on buildable cells of the hull's interior grid without overlapping a room, be priced in minerals or gas within the cap, and be allowed at the ship's level; `first-free` takes the first such position from the top-left. It is verified only when a later ship read shows the new room there. An uncertain placement blocks every later placement on that account. No policy ever places a room, and `--plan-only` checks the authorization without logging in.
- `--mode upgrade-ship` upgrades one ship's hull and nothing else: `run.py --fleet-execute --registry PATH --authorization PATH --identity-salt-env NAME --mode upgrade-ship --upgrade-ship DESIGN_ID`. Exactly one account may be enabled, and the authorization must list `upgrade-ship` in `modes`, `upgrade_ship` in `actions`, and a `hull_upgrades` entry for that account naming the same hull design (`{"ship_design_id": 3}`). No dry run is needed. The live run reads the hull designs and a fresh copy of the ship. The requested design must be the ship's next hull: one level above its current hull design, with that design's `@RaceId`. The run refuses, and gives the reason, when there are no hull records, the race or level is unknown, there are several candidates or no cost, or an upgrade is already under way. It also refuses when minerals are below the hull's `@MineralCost`, or when that cost would exceed the minerals cap. A hull with a starbux price is never upgraded, and a gas price is checked like the mineral price, against the gas cap. The upgrade is verified when a later ship read shows the design as its hull (`@ShipDesignId`) or as the upgrade under way (`@UpgradeShipDesignId`). An uncertain upgrade blocks every later hull upgrade on that account. No policy ever upgrades a hull, and `--plan-only` checks the authorization without logging in.
- **training-v2 starts** (SPEC-14 step 4). In `--mode full` a training-v2 account needs its attempt store, provisioned once with `run.py --fleet-provision-training --registry PATH --fleet-journal-dir DIR --identity-salt-env NAME --account ALIAS`: it logs in, checks the account's game identity, sends no mutating request and creates `<journal dir>/training-attempts/<alias>.json`, then its establishment marker `<journal dir>/training-provisioned/<game identity>.json`. It never recreates a missing established store or replaces an unreadable one: the marker, or an account journal that records a start made under a training-v2 dry-run plan, shows the store existed, even when the whole `training-attempts/` directory is gone. A readable store whose marker is missing gets its marker back, without a login. The store, the marker and the lock live in the journal directory, so always give an account the same `--fleet-journal-dir`. After the account's identity is verified, every execute run of a training-v2 account, in any `--mode`, takes the account's non-blocking lock (`flock` on `<journal dir>/training-attempts/<game identity>.lock`, so the journal directory must be on a local file system) and holds it for the account's whole dispatch: planning, earlier progression actions, the start and its settlement. Only `--mode full` reads the store. An overlapping dispatch for the same identity skips the account with status `locked` and no account write; it does not count as stopped, and other accounts run independently. At most one start is sent per account per run. Immediately before sending, the run reads the store again and rechecks the crew member, the course, its authoritative price and currency, the balances, the remaining caps and the action slots this run has left on the runner's fresh read (a changed price is `price_unavailable`, anything else the crew skip code); then it writes the intent durably, and sends nothing when that fails (`intent_not_persisted`). A start is verified only when a fresh roster read shows the crew member changed from idle to the requested course with a running timer. Any other outcome, a settlement that cannot be written or a crash leaves the attempt unresolved or pending, and every later training start on the account pauses (`unresolved_attempt`), whatever the crew member or course, until `run.py --fleet-resolve-training --registry PATH --fleet-journal-dir DIR --identity-salt-env NAME --account ALIAS` records a reconciliation. It takes the account lock first (`locked` exits 1 before any login), then reads the roster once, read-only, and records whether the requested course started, another course runs or nothing runs; without a complete read newer than the attempt, or with a running course whose id is unknown, it changes nothing and exits 1. It journals nothing, but it links the attempt to its journal event (also when the settlement was never written), so after a `not_running` resolution both the dry run and the execute run plan that crew member and course again. Before any login, a training-v2 account is refused with one code per line: `dry_run_stale`, `state_missing`, `state_unreadable`, `not_authorized` (the account is not named, or a full-mode authorization lacks `add_training`) and `legacy_run_not_skipped` (in `--mode full`, its legacy daily run account must be in `legacy_run_skipped`; `legacy_run_serialized` is not enough there). Under "Training starts" the run prints, one skip code per line, each start the plan skipped, each start it skipped while running (the recheck under the lock, an intent that could not be written, a store refusal before sending) and a locked or unusable account; the one-start-per-run limit has no skip code and shows only in the reconciliation table. A starbux price is never paid. `--plan-only` makes the live run's pre-login store checks (read-only, no lock, no login), so a missing or unreadable store refuses it too. The dry run takes no lock and reads the store only for operator resolutions. Neither checks for an unresolved attempt, so an unresolved account still shows its planned start there. training-v1 is unchanged.
- **Authorized actions only.** The plan is made from a fresh snapshot as in the dry run. Requests for actions the authorization does not allow, or at a time it does not cover, are rejected and never attempted. Budgets are the tighter of the registry's budget and the authorization's cap for minerals and gas, and are passed to the policy as spend caps. Starbux spending is always disabled, whatever the registry says. With `run_pvp_battle` authorized, each battle is checked against the authorization's battle cap using the account's journal events, and is refused when the journal cannot be read.
- **Stops.** An account stops on its first `contradicted` result, on an `unknown` result of a non-idempotent action, on an isolation refusal (wrong or duplicate game identity, foreign snapshot or journal), when an action's planned cost plus this period's charged spend would exceed a cap, when a non-idempotent action other than a battle has no planned cost (its spend could not be checked against the caps), when the battle cap is full, when a battle would start with less than 1 of a capped mineral or gas budget left (a battle first rearms through `RebuildAmmo3`, whose cost the repo does not record), and on a previous uncertain attempt. Each refusal is journaled as a `skipped` event. The fleet stops when `<journal dir>/STOP` exists or when more than `--halt-share` (0 to below 1, default 0, so any stopped account halts the rest) of the enabled accounts stopped. Both are checked before each account and between actions, so accounts still running stop before their next action; in concurrent mode, an action already in flight finishes.
- **Record.** Every attempt is journaled in the account's journal. Each run writes `<journal dir>/runs/<UTC time>.json` with the authorization hash and owner, the registry hash, each account's policy version, the game version (the client version this build declares, and the server's game version read at each login: per account, and at the top level when every account agrees, else `null`), start and end times, the stop reason, and per account the status, reason, dry-run id, game identity fingerprint, counts, spend, remaining budget, each result's attempt id and outcome, and the plan's rejected candidates with their reasons.
- **Output.** The accounts table, a reconciliation table (one row per action: attempted, outcome, reason), for training-v2 accounts a "Training starts" table (one skipped crew member or role per row with its skip code), the fleet report, the alerts and an "After the run" list (dashboard path, summary e-mail status, any post-run error). The exit code is 0 when every enabled account completed, the fleet did not stop, the alerts and the dashboard were produced and no critical alert fired, otherwise 1.
- **After the run** ([SPEC-11](docs/specs/SPEC-11-alert-delivery.md)). Once every account has finished, the default [alert rules](docs/baseline/alerts.md) (including the training rules: contradicted training attempts, a high failed-or-unknown training rate, crew idle in a training room, which needs training decision records that no action writes yet) are evaluated over the registered accounts' journals and the isolation audit, and the alerts go into the run record (`alerts`). The dashboard (as `--report dashboard`, with the registry) is written atomically to `--dashboard-out PATH`, by default `<journal dir>/dashboard.html`; the record names it (`dashboard`). A critical alert makes the exit code 1 only then, so every account still runs. If a journal cannot be read, the alerts cannot be evaluated or the dashboard cannot be written, the reason goes into the record's `post_run_errors` and the exit code is 1; the run record is still written. `--dashboard-out` must not name a journal, the registry, the authorization or the stop file, and its directory must exist (checked before any login). `--plan-only` writes no dashboard and sends no e-mail.
- **Summary e-mail** (off by default). With all three of `--smtp-email`, `--smtp-password-file` and `--recipient`, the run sends one plain-text e-mail through the same SMTP server as the log delivery, after the run record is written: the alert counts by severity in the subject, the account statuses, the run record and dashboard file names, and the alerts listed under Critical, Warning and Info. Subject and body pass through the fleet scrubber. Without the flags nothing is sent. One or two of the flags, or an unreadable or empty password file, refuse the run before any login. A failed delivery is logged (scrubbed) and shown, and does not change the exit code.
- **Secrets.** The dry run's scrubbing applies: credentials, the salt, the SMTP settings, raw user ids and display names stay out of the output, the log, the journals, the run record, the alerts and the summary e-mail.
- `--plan-only` makes the same checks, then prints, from each account's latest dry run, what the run would execute, which planned actions the authorization does not allow, and the caps. It never logs in, executes or writes a run record. The real run plans again, so it can differ.
- `--concurrent N` and `--fleet-journal-dir DIR` work as in the dry run. `--fleet-execute` refuses `--fleet-dry-run` and the single-account login, battle, progression and report flags, and takes the SMTP flags only for the summary e-mail; `--authorization`, `--mode`, `--plan-only`, `--halt-share` and `--dashboard-out` are refused without it.

### Offline reports

`--report` prints a report from local journal files and exits (`dashboard` writes an HTML file instead). It needs no login: it never creates a device or client, prompts for a password, or opens a network connection.

```bash
python run.py --report progression --journal tachikoma-progression.log
python run.py --report pvp --journal battles.log --report-format json
python run.py --report fleet --journal alpha.log --journal bravo.log --registry fleet.json
python run.py --report dashboard --journal alpha.log --journal bravo.log --registry fleet.json --output dashboard.html
python run.py --report training --journal alpha.log --journal bravo.log --report-format json
```

- `progression`: per-account, per-day verified actions, success rate and failure ledger (see [docs/baseline/progression-metrics.md](docs/baseline/progression-metrics.md)).
- `pvp`: the battle scorecard. No experiment schedule is applied, so every strategy shows as `none`.
- `fleet`: throughput per account and for the fleet. Events are grouped by their own `account_alias` across all `--journal` files, so the file an event came from does not matter. With `--registry`, the isolation audit runs too and its incidents are counted. Because events are grouped by alias, the audit's `foreign-event` rule cannot fire here; the other rules apply.
- `dashboard`: one self-contained HTML page with summary tiles (attempted, verified, success rate, uncertain, incidents), the progression table, the PvP scorecard, the fleet table, the audit incidents and the failure ledger. Rates show their sample size; values that were not observed show as `n/a`, and without `--registry` the incident count is `n/a` because the audit did not run. The page has no scripts, external assets or network references, escapes every value, and follows the system light or dark theme. It holds no generation time, so the same journals give the same file. `--output PATH` is required; the file is replaced atomically (owner-only permissions), its directory must exist, it may not be one of the `--journal` files or the `--registry` file, and the path is printed. `--output` is refused with any other report.
- `training`: crew training outcomes per account and for the fleet: training actions attempted by outcome, training starts attempted and verified, finishes, dry runs, skip reasons, consumables used, counts of records that break the training record contract, and idle crew-hours in training rooms (an upper bound) from the journals' training decision records, which no action writes yet (see [docs/baseline/training-report.md](docs/baseline/training-report.md)). Records are grouped by their own `account_alias` and duplicate attempt ids are counted once. Training points and the training cap need snapshots, so the report says snapshots were not provided and shows them as `n/a`. Crew show as stable `crew-` pseudonyms (the same as in the `training-stalled` alert); room ids, crew ids and free-text reasons are never printed.
- The daily workflow writes one training journal per account (see [Training journal](#training-journal)) and runs `--report training` over all of them into its job summary.
- `--journal PATH` is repeatable and required. A missing or malformed journal, an invalid registry, or (for `training`) a record whose `finished_at` has no time zone, prints an error and exits with code 2. An empty journal prints the report's empty output.
- `--report-format` is `markdown` (default) or `json`. `--registry` is read only for `fleet` and `dashboard` (never for `training`). The dashboard ignores `--report-format`.

### Battle Flow

The `--run-battle` flag triggers one end-to-end ship battle. The flow stops at the first step that fails, and nothing more is sent after it:
1. Ship HP check (must be 100%), from a fresh GetShipByUserId read, so damage from an earlier battle in the same run is seen. If the ship cannot be read, the battle does not start.
2. Trophy read (a fresh login). If the trophies cannot be read, the battle does not start. Each trophy read is an extra login, so every battle performs two extra logins (steps 2 and 9).
3. Rearm (RebuildAmmo3 for each category, in order). The first refused category (for example "Not enough resources.") stops the rearm, so no further category is sent, and the battle stops before CreateBattle9.
4. HeartBeat4 (keep session alive).
5. CreateBattle9 (initiate battle — **verified working** against live server). If it is refused or gives no battleId, the battle stops. No placeholder battleId is ever sent.
6. AcceptBattle5 (accept the battle — **verified working**: `MD5(accessToken + battleId + clientDateTime + SavyChecksum)`). If it is refused, the battle stops: no wait, no FinaliseBattle15.
7. Wait 300 seconds after a successful AcceptBattle5, with HeartBeat4 about every 60 seconds. Both the wait and the heartbeats follow the clock, so a sleep cut short never shortens the wait or sends extra heartbeats.
8. FinaliseBattle15 (finalize battle — **verified working**, battle accepted).
9. Trophy read again, also when FinaliseBattle15 failed. Both trophy values are logged.

Each battle therefore takes at least 5 minutes. Pressing Ctrl+C during the wait sends no FinaliseBattle15: the battle is left unfinalised, a warning is logged, and the next CreateBattle9 may be refused ("unfinalised battle"), which stops the next battle at step 5. A single `--run-battle` fights one battle; if its trophies dropped, that is logged as a warning and the run is not failed.

All 3 battle endpoints verified against live server with 5 accounts across CI run 31752041641.

To fight several battles in one run, add `--battle-loops N` (1 to 100, default 1, or `unlimited`) and optionally `--battle-interval SECONDS` (0 to 3600, default 60), for example `python run.py --run-battle --battle-loops 5 --battle-interval 120`. Each battle runs the full flow above, including the HP check and the rearm. The loop stops early when a battle does not complete (ship HP below 100%, trophies unreadable, rearm refused, CreateBattle9, AcceptBattle5 or FinaliseBattle15 failed), when trophies dropped during the battle, or when the trophies cannot be read after it; that does not fail the run. A trophy drop is logged as a warning even when the battle did not complete (for example FinaliseBattle15 failed after the battle was accepted). A battle that raises an error stops the loop and fails the run. With `--battle-loops unlimited` the loop has no count: it keeps fighting until one of those stops it, or until you press Ctrl+C. Ctrl+C during a battle or a pause, with any loop size, ends the loop without failing the run; a second Ctrl+C stops `run.py`. The daily steps run once, after the loop. Both flags need `--run-battle`, and the scheduled daily run still fights one battle.

### Crew Stat Formulas

Integrated from the *Crew Planning and Training Guide* by Raisinbunhk:
- `compute_final_stat(base, TP, equipment)` — final stat = base × (1 + TP/100) + equipment
- `compute_final_ability(base, TP, equipment%)` — final ability = base × (1 + TP/100) × (1 + equipment%)
- `compute_final_stamina(TP, equipment)` — final stamina = TP + equipment (additive)
- `get_tp_cap(rarity)` — training point caps: 3★=70, 4★=80, 5★=90, 6★=100, 7★=110
- `get_crew_level_cap(ship_level)` — level cap = ship_level × 4, max 40

### Ship Layout Analysis

Read-only layout evaluation — no HTTP mutations, no room-moving endpoints (PSS API doesn't expose them). The `analyzeShipLayout()` method fetches ship data and room designs, then evaluates:
- **Armor coverage**: percentage of critical rooms (reactors, weapons, shields) with adjacent armor
- **Repair proximity**: average distance from repair rooms to critical rooms
- **Weapon distribution**: left/right balance of weapons across the ship
- **Power balance**: reactor power generated vs estimated consumption
- **Overall defense score**: weighted average of the above (0-100)

Logs actionable recommendations: exposed critical rooms, missing repair/weapon/reactor rooms, weapon imbalance, bedroom capacity, pending upgrades. Runs automatically in the daily loop.

### Wiki Game Formulas

All 9 formulas from the [Pixel Starships Wiki](https://pixelstarships.fandom.com/wiki/Formulas) integrated as pure functions:

| # | Formula | Module | Key Functions |
|---|---------|--------|---------------|
| 1 | Room Reload | `sdk/game_formulas.py` | `room_reload_boosted`, `room_reload_powered`, `room_reload` |
| 2 | Crew Stat Buff | `sdk/crew_leveling.py` | `compute_final_stat`, `compute_final_ability`, `compute_final_stamina` |
| 3 | Escape | `sdk/game_formulas.py` | `escape_chance`, `escape_rate` |
| 4 | Dodge | `sdk/game_formulas.py` | `dodge_evasion` (post-July 2023 formula, capped at 80%) |
| 5 | Damage Reduction | `sdk/game_formulas.py` | `damage_reduction`, `effective_damage` |
| 6 | Fire Damage | `sdk/game_formulas.py` | `fire_damage_reduced`, `fire_crew_damage`, `fire_ap_damage` |
| 7 | Crew Stat by Level | `sdk/game_formulas.py` | `crew_stat_at_level` (ease_out / linear / ease_in) |
| 8 | Gas Draw Price | `sdk/game_formulas.py` | `gas_draw_price` (capped at 2M) |
| 9 | Trophy Gain/Loss | `sdk/game_formulas.py` | `trophy_gain` (capped 1-40) |

## Setup & Usage

1. Clone the repository to your local machine.
2. Install the required Python packages: `pip install -r requirements.txt`.
3. Run the script using Python: `python run.py`.

   Options:
   - `--auth-file`: Authentication string file for the game.
   - `--login-email`: Email for game login (password will be prompted or read from `--password-file`).
   - `--device-key`: Permanent device key (if not provided, generates new one).
   - `--smtp-email`: Email for SMTP (if email logging is desired; with `--fleet-execute`, the alert summary).
   - `--smtp-password-file`: Path to file containing SMTP password.
   - `--recipient`: Recipient email for the log.
   - `--password-file`: Path to file containing game password (for CI).
   - `--run-battle`: Run one end-to-end ship battle (at least 5 minutes: 300 s wait between AcceptBattle5 and FinaliseBattle15).
   - `--battle-loops`: With `--run-battle`, fight up to N battles in this run (1 to 100, default 1), or `unlimited` to keep fighting until a battle does not complete, a trophy drop, a battle raises, or Ctrl+C.
   - `--battle-interval`: With `--run-battle`, seconds between two battles (0 to 3600, default 60).

## Contributing

Contributions to enhance the script's functionality or efficiency are welcome. Feel free to fork the repository and submit pull requests.

## License

This project is licensed under the BSD 2-Clause License. See [LICENSE](LICENSE).

---

This README provides a basic overview of the repository. For more detailed information on specific components, please refer to the respective files or the source code comments.
