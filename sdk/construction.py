"""Construction slots that the Advanced Engineering research courses unlock: pure rules, no I/O and no clock.

Owner, 2026-11-29: an account has 2 construction slots, and each completed course "Advanced Engineering Lv1",
"Lv2" and "Lv3" adds one. Room upgrades, research and the ship upgrade share that one pool. When the pool is full,
the server refuses a further start with "You cannot build or upgrade more rooms. Please wait for other constructions
to be completed."

Records are the parsed XML mappings the client reads: ``ListAllResearchDesigns2`` designs, ``ListAllResearches``
records and the ``GetShipByUserId`` ``Ship``. Entries that are not mappings are ignored.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

# Exact @ResearchName of each course -> the Advanced Engineering level it completes. No alias, no case folding.
ADVANCED_ENGINEERING_COURSES = {
    "Advanced Engineering Lv1": 1,
    "Advanced Engineering Lv2": 2,
    "Advanced Engineering Lv3": 3,
}
# Construction slots by Advanced Engineering level (the index): 2 + level. Owner, 2026-11-29.
CONSTRUCTION_SLOTS = (2, 3, 4, 5)
# @UpgradeShipDesignId values that mean no ship upgrade is under way.
NO_HULL_UPGRADE = (None, "", "0")
RESEARCHING = "Researching"
COMPLETED = "Completed"
UPGRADING = "Upgrading"


def _mappings(records: Any) -> list[Mapping]:
    """The mapping entries of ``records``: one mapping, an iterable of records, or nothing."""
    if isinstance(records, Mapping):
        return [records]
    if isinstance(records, Iterable) and not isinstance(records, (str, bytes)):
        return [record for record in records if isinstance(record, Mapping)]
    return []


def _designs_by_id(research_designs: Any) -> dict[Any, Mapping]:
    """Design id -> its first design in payload order."""
    designs: dict[Any, Mapping] = {}
    for design in _mappings(research_designs):
        designs.setdefault(design.get("@ResearchDesignId"), design)
    return designs


def advanced_engineering_level(research_designs: Any, researches: Any) -> int:
    """The highest Advanced Engineering course completed, 0 to 3.

    A course counts when a research record of its design is ``Completed`` and the design's @ResearchName is exactly
    one of ``ADVANCED_ENGINEERING_COURSES``. A missing, non-text or near-miss name (such as "Advanced Engineering" or
    "Advanced Engineering Lv4") counts as not completed, and so does a record whose design is unknown.
    """
    completed = {record.get("@ResearchDesignId") for record in _mappings(researches)
                 if record.get("@ResearchState") == COMPLETED}
    level = 0
    for did, design in _designs_by_id(research_designs).items():
        name = design.get("@ResearchName")
        if did is not None and did in completed and isinstance(name, str) and name in ADVANCED_ENGINEERING_COURSES:
            level = max(level, ADVANCED_ENGINEERING_COURSES[name])
    return level


def construction_capacity(level: int) -> int:
    """Construction slots at Advanced Engineering ``level`` (0 to 3), from ``CONSTRUCTION_SLOTS``."""
    if isinstance(level, bool) or not isinstance(level, int) or not 0 <= level < len(CONSTRUCTION_SLOTS):
        raise ValueError(f"Advanced Engineering level must be an integer from 0 to {len(CONSTRUCTION_SLOTS) - 1}: "
                         f"{level!r}")
    return CONSTRUCTION_SLOTS[level]


def researching_designs(research_designs: Any, researches: Any) -> list[Mapping]:
    """The design of each research in progress, in record order.

    Only the first record of each known design counts, and a ``Researching`` record of an unknown design does not:
    the same records the daily run counted before Advanced Engineering was read.
    """
    designs = _designs_by_id(research_designs)
    seen: set = set()
    found = []
    for record in _mappings(researches):
        did = record.get("@ResearchDesignId")
        if did not in designs or did in seen:
            continue
        seen.add(did)
        if record.get("@ResearchState") == RESEARCHING:
            found.append(designs[did])
    return found


def research_in_progress(research_designs: Any, researches: Any) -> int:
    """How many research are in progress (``researching_designs``)."""
    return len(researching_designs(research_designs, researches))


def constructions_in_progress(ship: Mapping, researching: int) -> int:
    """Constructions using a slot: ``researching`` plus the ship's upgrading rooms plus its ship upgrade, if any."""
    if not isinstance(ship, Mapping):
        raise TypeError(f"ship must be a mapping: {type(ship).__name__}")
    rooms = ship.get("Rooms")
    upgrading = sum(room.get("@RoomStatus") == UPGRADING
                    for room in _mappings(rooms.get("Room") if isinstance(rooms, Mapping) else None))
    hull = ship.get("@UpgradeShipDesignId")
    hull = hull.strip() if isinstance(hull, str) else None
    return researching + upgrading + (hull not in NO_HULL_UPGRADE)


def research_free_slots(capacity: int, in_progress_total: int, researching: int) -> int:
    """Research starts the pool allows now.

    The shared pool's free slots, but never more than ``capacity - 1`` research in all: one slot is left for room or
    ship work, which the daily run starts after research. At level 0 with no ship read (``in_progress_total`` equal to
    ``researching``) this is one start when no research is running and none otherwise.
    """
    return max(0, min(capacity - in_progress_total, (capacity - 1) - researching))


def research_candidates(research_designs: Any, researches: Any) -> list[Mapping]:
    """One design per research line, in payload order: the line's first design without a research record.

    A record in any state removes its design. A line with a course in progress offers nothing: its next course
    cannot start before that one ends.
    """
    recorded = {record.get("@ResearchDesignId") for record in _mappings(researches)}
    lines_done = {design.get("@RootResearchDesignId") for design in researching_designs(research_designs, researches)}
    candidates = []
    for design in _mappings(research_designs):
        root = design.get("@RootResearchDesignId")
        if design.get("@ResearchDesignId") in recorded or root in lines_done:
            continue
        candidates.append(design)
        lines_done.add(root)
    return candidates
