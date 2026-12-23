# Battle-Flow Classifiers: Mineral, Gas, Difficulty

How the Pixel Starships client decides and renders the enemy-ship resource-richness
and difficulty labels shown on the pre-battle inspect/matchmaking screen.

Source: static analysis of the installed macOS client
(`/Applications/Pixel Starships.app`, CFBundleVersion 19729, Unity 6000.0.85f2,
arm64 slice of `GameAssembly.dylib` disassembled via Il2CppDumper v6.7.46 dump +
capstone). All addresses are arm64 RVAs. No live requests were made.

## Display site

`InspectUI.MatchFound(PSBattle, PSShip, PSUser)` (0xCCC4DC) calls:

| Call | RVA | Role |
| --- | --- | --- |
| `InspectUI.ShowDefaultMatchInfo()` | 0xCCCFC0 | fills mineral/gas/trophy/supply/score/power panels |
| `InspectUI.SetupMatchDisplay(PSShip, PSUser)` | 0xCCC238 | name / ship design / alliance text |
| `InspectUI.GetStarChanceText(int)` | 0xCCDA94 | colorized star-battle chance % |

`ShowDefaultMatchInfo` reads everything from
`BattleManager.Instance.currentBattle` (`SingletonManager<object>.get_Instance`
0x1DB0B7C, then field `0x60` = `BattleManager.currentBattle`). The PSBattle is
the object built from the CreateBattle9 / VerifyBattle XML, so every classifier
input below is already present in the battle XML attributes the server sends.

## 1. Mineral classifier

`InspectUI.GetRewardName(double ratio)` (0xCCDC9C):

```
ratio = AttackerWinMineralsResult / AttackingPSShip.MineralCapacity   // float; 0.0 if capacity == 0
```

- `PSBattle.AttackerWinMineralsResult` — field `0xF0` (XML `WinMineralsResult`).
- `PSShip.get_MineralCapacity` (0xC521F4) = `ShipDesign.MineralCapacity`
  (ShipDesign `0x120`) + Σ rooms where `RoomDesign.RoomType == RoomType.Storage (7)`
  and `RoomDesign.ItemType == ItemType.Mineral (1)`, each adding room capacity
  (room `0xAC`). Denominator is the ATTACKER's (your) ship.

Tier thresholds (`fcmp d0, d1; b.ls` chain, exact double constants):

| ratio | PotentialResourceReward | value |
| --- | --- | --- |
| ≤ 0.03 (`0x3F9EB851EB851EB8`) | `BARREN` | 0 |
| ≤ 0.06 (`0x3FAEB851EB851EB8`) | `POOR` | 1 |
| ≤ 0.09 (`0x3FB70A3D70A3D70A`) | `MEDIUM` | 2 |
| ≤ 0.20 (`0x3FC999999999999A`) | `WEALTHY` | 3 |
| > 0.20 | `JACKPOT` | 4 |

Display string: `LocalizationManager.GetLocalizedText(Enum.ToString(enum, tier))`
(0x8FC538). If `PSBattle.AttackerBaseWinMineralsResult` (`0x10C`) ≥ 1, a bonus
percent is appended: `pct = RoundToInt(win / base * 100.0 - 100.0)`
(`PrimitiveExtensions.RoundToInt` 0xBBFA8C); when `pct >= 1` the text is
`String.Format("{0} : {1}", label, pct)` (fmt literal `'{0} : {1}'`), otherwise
the bare tier label.

Panels: `targetMineralPanel/Text` (0x58/0x60) SetActive(true);
`targetMineralLossPanel` (0x68) SetActive(false).

## 2. Gas classifier

Identical code path (0xCCD254–0xCCD3B0):

```
ratio = AttackerWinGasResult / AttackingPSShip.GasCapacity
```

- `PSBattle.AttackerWinGasResult` — `0xF4` (XML `WinGasResult`);
  base = `AttackerBaseWinGasResult` (`0x110`).
- `PSShip.get_GasCapacity` (0xC5230C) = `ShipDesign.GasCapacity` (ShipDesign
  `0x124`) + Σ rooms with `RoomType == Storage (7)` and `ItemType == Gas (2)`.

Same `GetRewardName` thresholds and `"{0} : {1}"` formatting. Panels:
`targetGasPanel/Text` (0x78/0x80) on, `targetGasLossPanel` (0x88) off.

## 3. Difficulty classifier

Enum: `PixelStarships.PotentialTrophyReward { EVEN = 0, LOWER = 1, HIGHER = 2 }`
(TypeDefIndex 3604). Rendered on the trophy panel (`targetTrophyPanel/Text`
0x98/0xA0) as `GetLocalizedText(Enum.ToString(PotentialTrophyReward, v))` plus a
text color from `ColorHelper.GetColor(ColorPresets)`.

Two paths in `ShowDefaultMatchInfo`:

**Trophy-compare path** (when `Setting.IsFlagEnabled(0x8000)` AND defender
`PSUser.UserType == 1` AND `PSUser.DailyPVPAttacksAvailable`): compares
`DefendingPsUser.Trophy` (PSUser `0x178`) with the local player's
`UserManager.Instance.user.Trophy`:

- defender == mine → `EVEN`
- defender > mine → `HIGHER`
- else → `LOWER`

**Default path** (otherwise), from battle results `w8 = PSBattle.WinTrophyResult`
(`0xEC`), `w9 = PSBattle.LoseTrophyResult` (`0x12C`):

- `WinTrophyResult < 1` → panel shown plain, no classifier.
- `win * 1.3 > lose && lose * 1.3 > win` → `EVEN` (1.3 = float bits `0x3FA66666`)
- else `win >= lose` → `HIGHER`
- else → `LOWER`

Colors (`ColorHelper.GetColor`, 0xBBE46C, `ColorPresets` enum): LOWER →
`Elite` (3), EVEN → `Unique` (4), HIGHER → `Hero` (6). Exact RGB values live in
a runtime-populated dictionary, not in metadata. `targetTrophyLossPanel` (0xA8)
is set inactive.

## Other match-screen numbers (same method)

- Supply: `AttackerWinSupplyResult / AttackerBaseWinSupplyResult` percent, plain
  integers, shown when ≥ 1 (panels 0x48/0x50).
- Power score (remote-config gated, `MatchmakingController` config field
  `[x8+0xb8] → [x8+0x10]`): `targetPowerScoreText` =
  `DefendingPSShip.PowerScore.ToString()` (PSShip `0x1C0`, getter 0xC2C8C0).
- Star-battle score (only `PSBattle.IsStarBattle` `0x210`):
  `"{AttackerBaseWinScoreResult(0x120)} : {AttackerWinScoreResult(0x104) - base}"`.
- Star chance (`GetStarChanceText(chance)`): `0` → `<color=grey>0</color>%`;
  1–20 `<color=red>`, 21–40 `<color=orange>`, 41–60 `<color=white>`,
  61–80 `<color=yellow>`, ≥81 `<color=lime>`, formatted
  `{colorOpen}{chance}</color>%` via `String.Concat`.

## Automation guidance

To predict the client labels from API data alone:

1. Take the battle XML (`CreateBattle9`/`VerifyBattle2`/`ListPvPBattles2`
   entries): `WinMineralsResult`, `WinGasResult`, `BaseWinMineralsResult`,
   `BaseWinGasResult`, `WinTrophyResult`, `LoseTrophyResult`.
2. Compute your own ship's capacities (design capacity + Σ Storage rooms by
   ItemType) — the enemy's capacity is irrelevant to the label.
3. Apply the tier tables above; percentages `RoundToInt(win/base*100 - 100)`
   shown only when ≥ 1.
4. Difficulty from `WinTrophyResult` vs `LoseTrophyResult` with the 1.3x band,
   or direct trophy comparison when the 0x8000 setting flag path applies.

## Verification pointers

- `GetRewardName` threshold chain: disasm at 0xCCDC9C–0xCCDE2C (constants
  inlined via `movk` chains).
- Enum identity is resolved from `script.json` metadata-usage slots:
  `0x52F8068 = PotentialResourceReward_TypeInfo`,
  `0x52F8070 = PotentialTrophyReward_TypeInfo` (decoded from slot tokens:
  `type = tok >> 29`, `index = (tok & 0x1FFFFFFE) >> 1` → `stringliteral.json`).
- String literals: fmt `'{0} : {1}'` at slot 0x53951E8; star-chance color tags
  at 0x5364418–0x5364810.
