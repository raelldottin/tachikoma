# FinaliseBattle15 checksum check against the owner's capture

Date: 2026-12-16. Provenance: the owner's own proxy capture `~/pss-mitm-capture.jsonl`
(hybrid mitmproxy + JSONL, 2026-08 to 2026-11, uncommitted). No live request was made
for this check; every request below was already in the owner's capture.

## Question

`sdk/client.py` `finaliseBattle15` builds its checksum by static analysis of the IL2CPP
metadata: `MD5(battleId + clientOutcomeType + clientEndFrame + clientResultString +
attackingShipHp + clientVersion + accessToken + checksum_key + savy_checksum)`. Does that
formula reproduce the checksums the shipping client actually sends?

## Method

The capture holds 8 real (non-synthetic) `FinaliseBattle15` requests. For each one the
formula above was recomputed from the request's own URL parameters and compared with the
checksum on the wire. A brute force then searched permutations and subsets of the
request's parameters (with `checksum_key` inserted at any position or absent,
`Savvy!s0d@` trailing/leading/absent), plus variants: `ChecksumPasswordWithString(token)`
in place of the raw token, the reply's `Hp` string in place of the scaled
`attackingShipHp`, and the battle's `RandomSeed` where the capture pairs it. About
1.2 million MD5 candidates were tested.

## Result

The static formula reproduces 0 of 8 captured checksums, and no brute-force candidate
matches either. The true preimage therefore includes data that is not in the request
(internal battle state, or differently-scaled values).

Sanitized request shapes (battle ids replaced per the live-sanitized convention; no
tokens or checksums are recorded here):

| Battle | Outcome | End frame | Result string | Attacking ship HP | Client version |
| --- | --- | --- | --- | --- | --- |
| BATTLE-1 | 1 | 1656 | (empty) | 1103 | 1.02 |
| BATTLE-2 | 1 | 2428 | (empty) | 2431 | 0.999.59 |
| BATTLE-3 | 1 | 2451 | (empty) | 3949 | 0.999.59 |
| BATTLE-4 | 4 | 7200 | (empty) | 4000 | 0.999.59 |
| BATTLE-5 | 1 | 2495 | (empty) | 4000 | 0.999.59 |
| BATTLE-6 | 2 | 2538 | (empty) | 0 | 0.999.59 |
| BATTLE-7 | 1 | 1199 | (empty) | 1500 | 1.02 |
| BATTLE-8 | 1 | 1679 | (empty) | 1479 | 1.02 |

The same capture also records the bot's own `FinaliseBattle15` requests of 2026-08-10
(sent with the static formula, synthetic battle ids): all were refused with
`An error occurred.`

## Consequence

The bot's live finalises are not refused when the battleId is real: tachikoma.log
records 1400+ end-to-end battle flows with a successful finalise line and no
`FinaliseBattle15 failed` warning outside the three stuck-state runs of 2026-12-15 and
2026-12-16 (the server answered `Battle already finalized.` there). So the flow works
in practice despite the wrong formula, but the entry's formula claim stays
static-analysis only: the shipping client sends something else, and what it sends is
not reproducible from the request alone.
