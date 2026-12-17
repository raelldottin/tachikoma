"""The dropship's crew sold for minerals: pure rules, no I/O, no clock.

Every day the dropship offers one crew for minerals (LiveOps@CommonCrewId, priced at its CharacterDesign@MineralCost)
and one hero crew for starbux (LiveOps@HeroCrewId). The daily run buys only the mineral one. Buying it is
UserService/CollectDailyReward2 with dailyRewardStatus=CommonCrew. User@DailyRewardStatus is a bit mask of what the
account took today, with the flags of the game client's DailyRewardStatus enum (Box 1, CommonCrew 2, HeroCrew 4, then
the cargo slots).

The argument the server expects for CommonCrew is assumed to be the CommonCrewId (the Box collect sends
LiveOps@DailyRewardArgument); no live capture of a dropship crew purchase exists yet. A wrong argument is refused by
the server and spends nothing.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Optional

BOX = 1
COMMON_CREW = 2
HERO_CREW = 4


@dataclass(frozen=True)
class MineralCrewOffer:
    """Buy the dropship's crew ``crew_design_id`` (shown as ``name``) for ``mineral_cost`` minerals."""

    crew_design_id: str
    name: str
    mineral_cost: int


@dataclass(frozen=True)
class Skip:
    """Do not buy; ``reason`` is logged."""

    reason: str


def _whole(value) -> Optional[int]:
    """A whole non-negative number written as plain digits, else None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and value.isascii() and value.isdigit():
        return int(value)
    return None


def reward_taken(status, flag: int) -> Optional[bool]:
    """Whether ``flag`` is set in a User@DailyRewardStatus value; None when the status is unreadable."""
    flags = _whole(status)
    if flags is None:
        return None
    return bool(flags & flag)


def plan_mineral_crew(common_crew_id, design: Optional[Mapping[str, str]], daily_reward_status,
                      minerals) -> MineralCrewOffer | Skip:
    """Whether to buy today's dropship crew for minerals.

    Buys only when a crew is on sale, it was not bought today, its design is known with a whole positive
    @MineralCost and no gas price, and the account holds strictly more minerals than the price (the strict rule the
    research step uses for gas). An unknown price, status or mineral total never buys.
    """
    crew_id = _whole(common_crew_id)
    if not crew_id:
        return Skip("no crew is sold on the dropship today")
    taken = reward_taken(daily_reward_status, COMMON_CREW)
    if taken is None:
        return Skip("today's dropship status is unknown")
    if taken:
        return Skip("the dropship crew was already bought today")
    if design is None:
        return Skip("the dropship crew's design is unknown")
    cost = _whole(design.get("@MineralCost"))
    if not cost:
        return Skip("the dropship crew has no mineral price")
    gas = design.get("@GasCost", "0")
    if _whole(gas) != 0:
        return Skip("the dropship crew also costs gas")
    held = _whole(minerals)
    if held is None:
        return Skip("the mineral total is unknown")
    if held <= cost:
        return Skip(f"not enough minerals: have {held}, need more than {cost}")
    name = design.get("@CharacterDesignName") or f"design {crew_id}"
    return MineralCrewOffer(str(crew_id), name, cost)
