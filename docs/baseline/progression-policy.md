# Progression policy (R2 / AUTO-005)

`sdk/policy/` turns one [account snapshot](account-snapshot.md) plus static design data into a `Plan`: an ordered list of [catalog](action-catalog.md) `ActionRequest`s, and every candidate it rejected with the reason. Policies are pure and versioned by name. Design data (`DesignData.from_records` parses the client's `RoomDesign` and `ResearchDesign` records) is passed in, never fetched.

## baseline-v1

`baseline-v1` reproduces `run.py`'s current daily order as far as the catalog can express it. That gives automated runs today's behaviour as their comparison baseline, not an invented strategy.

1. **Research** (`Client.upgradeResearches`): for each research line (`@RootResearchDesignId`), the first design that is neither researching nor completed. A line with research already in progress is skipped. Starbux-priced research is rejected unless `allow_starbux_spend=True`. The plan still holds at most one research per line and counts no construction slots, while the daily run now fills the slots that Advanced Engineering frees (see [Construction slots (daily run)](#construction-slots-daily-run)). The queued slice `advanced-engineering-planner-cap` brings that cap to the planner.
2. **Room upgrades** (`Client.upgradeRooms`): each room whose design has an upgrade (`@UpgradeFromRoomDesignId`) and is not already upgrading. Every admitted upgrade is followed by `collect_all_resources`, as `upgradeRooms` collects after each request.
3. **Daily reward** (`collect_daily_reward`).

Rules applied to every candidate:

- The action's catalog preconditions must hold on the snapshot. A section that wasn't observed yields no action, only a rejection.
- Costs (`mineral:N` or `gas:N`) are checked against the observed balance minus `mineral_reserve` / `gas_reserve`, and deducted cumulatively across the plan. An unobserved balance blocks priced actions.
- `max_mineral_spend` / `max_gas_spend` (default `None`, no cap) cap the total planned spend of each resource. They're applied to the snapshot the plan is made from, so each candidate must fit both `balance - reserve` and `cap - already planned`. The [fleet orchestrator](fleet-accounts.md#orchestration) passes remaining budgets here.
- An unknown cost is never treated as free. A candidate is rejected with `cost unknown: ...` when a room upgrade has no `@PriceString` or one that isn't `kind:N` with a whole non-negative `N` (for example `mineral:1,500`), when research has no parseable `@GasCost`, or when research has an `@StarbuxCost` that doesn't parse. A *missing* `@StarbuxCost` counts as 0: gas-priced research carries no starbux price, and `Client.upgradeResearches` reads it the same way.
- `max_requests` truncates the plan, and the dropped requests are listed as rejections.

## Differences from run.py

- **Training is not modelled by baseline-v1** (nor by fleet-v1 and hull-reserve-v1, which build on it). Every such plan carries an `add_training` rejection saying so. [training-v1](#training-v1) models it.
- **Spend is deducted cumulatively.** `run.py` re-checks its last collected totals, while baseline-v1 subtracts planned spend, so it is slightly more conservative within one plan.
- **No concurrency cap in the plan.** The server's concurrent-construction limit is discovered at execution time; the R2 scheduler stops on it. The daily run's research step counts construction slots before it starts research: see [Construction slots (daily run)](#construction-slots-daily-run).
- **No lab-first order.** The daily run tries the lab room first after a lab-upgrade research refusal (see [Lab-first room upgrade](#lab-first-room-upgrade-daily-run)); baseline-v1 does not model that order.
- Steps outside the catalog (flying starbux, task rewards, mining drones, market and messages, crew upgrades) are not part of the plan.

## Construction slots (daily run)

The owner confirmed these facts on 2026-11-29:

- An account has 2 construction slots. Each completed research course "Advanced Engineering" (level 1), "Advanced Engineering Lv2" (level 2) and "Advanced Engineering Lv3" (level 3) adds one, so the account has 2 to 5 slots.
- Upgrading rooms, research in progress and the ship upgrade share that one pool.
- When the pool is full, the server refuses a start with "You cannot build or upgrade more rooms. Please wait for other constructions to be completed."

`Client.upgradeResearches` applies them through `sdk/construction.py`, which is pure (no I/O, no clock):

- **Level.** The level is the highest course whose research record is `Completed` and whose design's `@ResearchName` matches one of the three names exactly. There is no alias: "Advanced Engineering Lv1", "Advanced Engineering Lv4", extra spaces or a different case reads as not completed.
- **Counting.** Research in progress counts the `Researching` records of known designs. From level 1, one `GetShipByUserId` read adds each room whose `@RoomStatus` is `Upgrading`, plus 1 when `@UpgradeShipDesignId` names a hull (not empty and not `"0"`).
- **Rule.** Research starts allowed = `max(0, min(capacity - in progress, (capacity - 1) - research in progress))`. Research never holds the last slot, which stays for room or ship work, because `run.py` runs `upgradeRooms` after `upgradeResearches`. Rooms and a ship upgrade already under way count against the pool, so they may hold that slot themselves, and then `upgradeRooms` meets a full pool.
- **Level 0** reads no ship. The rule is then one start when no research runs and none otherwise, so the requests are exactly those of the daily run before this change.
- **Ship read failure.** When the ship read fails at level 1 or above, the level-0 rule applies and a warning is logged. The ship is not read when research alone already fills its slots, nor when no research line offers a course.
- **Starts.** Each research line offers one design, its first without a research record, and a line with a course in progress offers none. Every start keeps the strict `gas < gasTotal` rule (RS1), with the gas already spent this step deducted. Resources are collected once before the first start, as before, and then only between starts, when the gas left after the starts so far still affords the next course; never after the last start. Starbux are never spent.
- **Refusal.** A lab-upgrade refusal uses no slot and no collect: research moves on to the next line, before or after a start. Any other refusal after at least one start (a full pool, too little gas or a failed request) stops research for the run and the step succeeds; the log reads "Research start refused after N start(s); stopping research for this run." and does not claim the slots are full. A refusal of the first attempt fails the step, as before. A lab-upgrade refusal also tells the room step to try the lab first (see [Lab-first room upgrade](#lab-first-room-upgrade-daily-run)).

Known follow-up: at level 0 the rooms and the ship upgrade are not counted. With both slots busy, the first start is refused and the step returns False, as it did before.

Course names (owner, 2026-11-29): the first course is named plain "Advanced Engineering", with no "Lv1" suffix, like "Advanced Training". The later courses are "Advanced Engineering Lv2" and "Advanced Engineering Lv3".

## Lab-first room upgrade (daily run)

The owner asked on 2026-11-29: when research is skipped because the lab needs an upgrade, upgrade the lab room first. `Client.upgradeResearches` and `Client.upgradeRooms` apply it in the daily run:

- **Trigger.** `AddResearch` answers "Please upgrade your lab room." `upgradeResearches` logs the skip, moves on to the next line as before, and sets `labUpgradeRequired`. It adds no request and no log line of its own.
- **Lifetime.** `upgradeResearches` resets the flag at its start, and `upgradeRooms` reads and clears it at its start, even when it then stops early (no room designs). Nothing is kept between runs or battle loops.
- **Which room is the lab.** A room whose own design's `@RoomType`, stripped and in exact case, is `Laboratory` or `Research` (`LAB_ROOM_TYPES`). A room name is never used. The fake and the benchmarks use `Laboratory`; `Research` is believed to be the live value. No live `ListRoomDesigns2` capture exists (`tests/fixtures` holds only synthetic room designs), so the live value is unverified. If live uses neither, the lab is never moved and the run behaves exactly as before.
- **What qualifies.** The first lab in ship order that is not `Upgrading`, was not already requested in this scan, has a design id, and has a next design (the first design whose `@UpgradeFromRoomDesignId` is its design id, wherever that row is) with a real id (not empty and not `"0"`) and a price of `gas:N` or `mineral:N` with `0 < N < total`. Starbux, an empty price and a price that isn't `kind:N` with whole digits never qualify.
- **Fresh totals.** With the flag set, `upgradeRooms` collects resources once before its first pass: research does not collect after its last start, so the gas total could still count gas research just spent. Without the flag there is no extra request.
- **Effect.** Each pass of `upgradeRooms` puts that lab first, logs "Research needs a lab upgrade: trying <lab> first." and keeps the other rooms in ship order. Everything else is unchanged: the lab takes the one construction slot research leaves, a blocker still stops room work, and the ship upgrade and its restart work as before (after a restart the lab goes first again). If no lab qualifies at the first pass, the log reads "No lab room can upgrade now; rooms keep ship order." and the order is exactly the ship order.
- **Lab that needs a hull upgrade.** When the lab put first is refused with "You need to upgrade your ship first." and the run makes no hull upgrade (it fails, one is under way, or the run's one try is spent), the log reads "The lab needs a ship upgrade first; rooms keep ship order." Lab first ends for the run and a new pass goes in ship order: the rooms ahead of the lab are tried, and reaching the lab stops room work with that blocker, as before lab first. The lab is not requested again.
- **Lab affordable mid-pass.** When no lab qualified at the start of a pass and the collect after a room upgrade makes one qualify, that pass stops and a new pass (a new ship read) puts the lab first, so the rooms after it in ship order do not spend the resources first. Rooms already requested stay requested. A lab that was already put first in this pass starts no new pass.
- **Price equal to the total.** The lab is moved only when its price is strictly below the total. The room loop itself still requests an upgrade priced exactly at the total, so such a lab is still requested in its ship-order turn.
- **Row order (R1).** The room loop only requests a room whose own design row comes before its upgrade row in `ListRoomDesigns2`. A lab moved to the front can then still go unrequested, which is why the log says "trying" and not "sent".
- **Lab level.** `ResearchDesign@RequiredLabLevel` is only logged with the skip; the decision does not read it. The server's refusal is the trigger.

`baseline-v1` does not model this order.

## hull-reserve-v1 (experimental)

`hull-reserve-v1` models hull-upgrade timing as a strategy to test, not a rule. `baseline-v1` stays the default; nothing selects this variant unless a [registry](fleet-accounts.md) profile names it as its `policy_id`.

**Hypothesis (unproven).** Once every crew member is at the current hull's crew level cap, crew progress waits on the hull, so minerals are better saved for the next hull upgrade than spent on room upgrades that delay it. This partly cuts against the community advice recorded in the [PvP research digest](../pss-pvp-research-digest.md) (section 4.8), which is to max rooms *and* crew before upgrading the hull. No trial has tested it, and the plan says nothing about whether it helps.

**Near the next hull upgrade** (`hull_hold`) means all of the following hold on the snapshot and the design data:

1. The hull level (`@ShipLevel`) is observed and at least 1.
2. The crew section is `complete`, has at least one member, and every member's level is observed.
3. The next hull raises the crew level cap. The cap is `sdk.pvp.config.crew_level_cap`: hull level × 4, at most 40 (`sdk/crew_leveling.py`). From hull 10 the cap is already 40, so the variant never holds there.
4. Every crew member is at or above the current cap. This is the crew criterion of `sdk.pvp.scoring.hull_upgrade_readiness`. Its other inputs (room max levels for the hull, native AI rules) are not in an `AccountSnapshot`, so they're not used.
5. `DesignData.hulls` has a design for the next level, and every such design has the same parseable mineral cost.

**Inputs.** `DesignData.from_records(ship_designs=...)` reads `ShipDesign` records into `HullDesign(design_id, level, mineral_cost)` from `@ShipDesignId`, `@ShipLevel` and `@MineralCost`. `@MineralCost` is not used anywhere else in the repository yet, so treat that field name as unverified. A missing or unparseable value is `None`, never 0. `hulls` is empty by default. When it's empty, the next hull's cost is unknown and the variant falls back.

**Behaviour.**

- When the ship is near, the plan is `baseline-v1` with `mineral_reserve` raised to the next hull's mineral cost. Minerals above that reserve are still spent. A room upgrade that `baseline-v1` would make and the hold refuses keeps baseline-v1's reason and adds the cause, for example `needs 300 mineral, 0 available above reserve (held for the hull 4 upgrade: mineral reserve raised from 0 to its 1100 mineral cost)`. Research, gas-priced rooms, the daily reward, spend caps, `max_requests` and the starbux rule are unchanged.
- In every other case the requests are exactly `baseline-v1`'s, and one extra rejection, `hull_reserve: not applied, planned as baseline-v1: <why>`, gives the reason. The reason can be: not near (crew below the cap), an unobserved hull level or crew level, an incomplete crew section, no crew, a next hull that doesn't raise the cap, no next-level hull design, an unknown or ambiguous next-hull cost (the snapshot doesn't say which hull design the ship upgrades to), or a configured `mineral_reserve` that already covers the cost.

**Limitations.**

- Nothing passes ship designs yet. `run.py --progression-dry-run`, the fleet contexts and the shipped simulation scenarios build `DesignData` from room and research records only. Until a caller supplies `ShipDesign` records, the variant always falls back. The simulated game also reports hull 1 and no crew.
- The live snapshot provider reads crew with `listAllCharactersOfUser`, so every character the account owns counts. One unlevelled spare keeps the ship "not near". A looser criterion, such as counting only crew assigned to rooms, would need a new versioned name, not a change to this one.
- A hull upgrade already in progress, and starbux-priced hulls, are not observed. Starbux is never spent either way.

**Comparing with baseline-v1.** Give comparable accounts `baseline-v1` and `hull-reserve-v1` as their `policy_id`, or run one account under each for matched periods. Then record an `sdk.experiments.Experiment` with `baseline="baseline-v1"`, `candidate="hull-reserve-v1"` and a stated metric. Good metrics are days from "crew capped" to an observed `hull_level` increase, and crew levels or trophies gained per day after it. Use [progression metrics](progression-metrics.md) such as `gained_per_hour` as a guard against starving the economy. Build `MeanSample`s from the per-period values and call `decide`. Only `adopt` with both intervals clear of each other supports switching. Until then, the variant is a hypothesis. See the [experiment loop](experiment-loop.md).

## training-v1

`training-v1` is `fleet-v1` followed by crew training. `sdk/policy/training.py` plans it with the pure planner in `sdk/training` (`plan_training` and the owner-approved `DEFAULT_STRATEGY`) from the same snapshot. Nothing selects it unless a [registry](fleet-accounts.md) profile names it as its `policy_id`. `--fleet-execute` needs a stamped dry run with the same policy id, so an operator must dry-run `training-v1` (and read its training block and rejections) before it can execute. fleet-v1 accounts, their dry-run stamps and the simulation golden digests are unchanged.

**Plan order.**

1. fleet-v1's requests, unchanged. `run.py` manages training last, and putting training last means the account's own economy requests run before any training request on the day. It does not contain a training fault: an uncertain start or consumable use stops the account and, under the default halt share, the fleet, every day until reconciled (see [known limitations](known-limitations.md)).
2. Every `finish_training`, in crew order. It is safe to retry, so stat gains are banked before a start (not idempotent) can stop the scheduler.
3. Every `add_training` and `use_consumable`, in crew order.

`max_requests` cuts the whole plan, so training is cut first. Under the orchestrator `max_requests` is the profile's `max_actions`: raise it on training-v1 accounts so the training block fits.

**Rules.**

- **Clock.** The plan is made at `snapshot.observed_at`, never the wall clock.
- **Deferral.** After a finish, the planner adds an advisory decision for the same crew, planned from the stats *before* the finish, so it may name the wrong tier. A once-per-run plan cannot see the state after the finish, so that decision is dropped and recorded as a rejection (`deferred to the next run: ...`). The next daily run plans it from fresh stats. Each crew member therefore trains once every two daily runs.
- **Plan-time checks.** Every training request goes through the catalog's preconditions on the snapshot, and a failure is a rejection. For example, a finish is planned only when the training ended at least 60 seconds before the observation, so it never pays to speed one up. A start needs an idle crew member. A consumable must be held in exactly one inventory record.
- **Skips.** Every crew member the planner skips gets a `training <id>` rejection with the reason code and detail, for example `training 105: unknown_role: 'Ada' has no training role`.
- **Fail closed.** A crew member whose training state, any of the nine stats, or fatigue was not observed, or whose id is not a positive whole number, is left out with a `training <id>` rejection. The parser would otherwise read each gap as a value (idle, 0 or dropped). No crew section, or no `TrainingDesign` or `CharacterDesign` records in the design data, plans no training and gives the reason as a `training` rejection. The snapshot is rebuilt into raw records and parsed again by `sdk.training.parse`, so a training end date that parser rejects (even one `sdk.state` accepts) skips that crew member.
- **Training errors.** A `ValueError` from `sdk.training` while planning (for example a custom strategy that rejects a consumable the item designs name) plans no training and is a `training` rejection (`training not planned: ValueError: ...`). fleet-v1's requests are kept.
- **Cost.** `add_training` and `use_consumable` cost no minerals or gas, so they carry an explicit zero (`{"minerals": 0, "gas": 0}`). The [execute gate](action-catalog.md) runs them under caps only with that declaration. `finish_training` plans no cost. No request ever names starbux.
- **Consumables.** `DEFAULT_STRATEGY` maps no consumables, so the item designs' consumables are attached (`parse_consumable_designs`, `with_consumables`). A live `use_consumable` still has to be listed in the authorization file, and the dry run shows it first.

**Design data.** `DesignData.from_records(training_designs=..., character_designs=..., item_designs=...)` keeps those records as raw `DesignRecord`s for the planner's parser, which is the single authority on their meaning. Character designs supply the training capacity and rarity, which the snapshot doesn't carry. They are empty by default, so other callers are unchanged. The live fleet path (`read_design_data`) fills them from the `listAllDesigns4` reply it already reads, but only for an account whose policy models training; for other accounts they stay empty. For such an account whose policy models training, a TrainingDesign or CharacterDesign list that reply did not give is read with `listAllTrainingDesigns2` or `listAllCharacterDesigns2` (read-only, the reads `run.py`'s training uses). A list that still gives none stays empty with an account note, and training-v1 plans no training and says why. Item designs come only from `listAllDesigns4`, so without it no consumable is planned. A research design reaches the parser as its id, root and name only: its level is the name's course number ("Fitness 203" is course 203 of the Fitness line, `sdk.training.parse.research_course`), as in the live `ListAllResearchDesigns2` reply, which carries no level attribute. The band research gates need Fitness or Education course 101 (primary T1), 201 (T2) or 203 (T3); secondary T1 is ungated. Simulation scenarios pass them in their `design` block.
