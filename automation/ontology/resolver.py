"""The control-plane resolver (SPEC-015 RA-ONT-002): one answer to each question ``model.json`` declares.

Each relation below is the one the supervisor already applies, written once. Every function is pure:
it reads only its arguments, with no file, network, subprocess, clock or environment access, and the
standard library only, so the supervisor stays deterministic and every case is an output-based test.
``automation/tests/test_ontology_equivalence.py`` runs each against the code it replaced, over
generated inputs, and requires the same answers.

Paths. A path or prefix is repository-relative text, read as ``normalize`` reads it. Three relations
use it, because the scope gate reads two kinds of scope two ways:

- ``in_allowed(scope, path)``: a slice's allowed paths, exactly as written. No case folding, no ``..``
  resolution, and ``a/**`` is the literal prefix ``a/**``. A ``.`` or blank prefix contains every path;
  an empty scope contains none (the queue schema doesn't admit one).
- ``in_owned(owned, path)``: supervisor-owned paths, folding case with ``casefold`` and resolving
  ``..``, because a case-insensitive file system writes ``Queue/`` to ``queue/`` and ``docs/../a`` is
  ``a``. An entry's trailing ``/**``, ``/*`` and ``/`` are dropped, and a bare glob owns everything.
- ``overlaps(first, second)``: whether two lanes' scopes could touch the same file, folding case with
  ``casefold``. An empty scope claims the whole repository.

Queues. A queue is the queue file's object: ``slices``, each with ``slice_id``, ``status`` and
``depends_on``. Where two records share an id, the first is the one read, as ``policy.find_slice``
reads it; the queue's integrity check refuses such a queue anyway. ``closure`` and ``cycles`` take
time linear in slices plus ``depends_on`` edges, and never recurse.

Proof levels. ``meets`` reads the ladder generated from the vocabulary (``ladder.py``).
"""

from __future__ import annotations

import posixpath
from collections.abc import Collection, Iterable, Mapping, Sequence
from pathlib import PurePosixPath
from typing import Any, Optional, TypeVar

from automation.ontology.ladder import PROOF_LEVELS

_S = TypeVar("_S", bound=Iterable[str])

PROOF_LADDER: dict[str, int] = {level: rank for rank, level in enumerate(PROOF_LEVELS)}

# --- Paths ------------------------------------------------------------------------------------


def normalize(path: str) -> str:
    """*path* stripped and in POSIX normal form: ``./x`` is ``x``, ``a//b`` is ``a/b``, ``""`` is ``.``; ``..`` stays."""
    return PurePosixPath(path.strip()).as_posix()


def _scope(scope: _S) -> _S:
    """*scope*, refused if it is one string: iterated, ``"./src"`` would be the prefixes ``.``, ``/``, ``s``..., and ``.`` contains every path."""
    if isinstance(scope, str):
        raise TypeError(f"a scope is a list of paths, not one string: {scope!r}")
    return scope


def _under(path: str, prefix: str) -> bool:
    return prefix == "." or path == prefix or path.startswith(f"{prefix}/")


def in_allowed(scope: Iterable[str], path: str) -> bool:
    """Whether *path* is inside one of the allowed-path prefixes in *scope*, exactly as written."""
    normalized = normalize(path)
    return any(_under(normalized, normalize(prefix)) for prefix in _scope(scope))


def owned_prefix(entry: str) -> str:
    """A supervisor-owned entry as the prefix it owns: ``a/``, ``a/**``, ``a/*`` and ``a`` are all ``a``.

    A bare glob, ``**`` or ``*``, owns the whole repository, ``.``. ``a/*`` owns all of ``a`` here, more
    than its glob says, so the scope gate never owns less than the runner profile's ``Edit(a/*)`` deny rule.
    """
    prefix = normalize(entry)
    while prefix.endswith(("/**", "/*")):
        prefix = prefix[: prefix.rindex("/")]
    return normalize(prefix) if prefix not in ("", "*", "**") else "."


def in_owned(owned: Iterable[str], path: str) -> bool:
    """Whether *path* is under a supervisor-owned entry in *owned*, ignoring case and ``..`` steps.

    Both the path as spelled and the path it resolves to count, so ``automation/queue/../../src/x``
    and ``docs/../automation/queue/x`` are both under ``automation/queue``. The spelled path is
    normalized again before it is resolved, as the scope gate has always done.
    """
    prefixes = [owned_prefix(entry).casefold() for entry in _scope(owned)]
    spelled = normalize(path)
    resolved = posixpath.normpath(normalize(spelled))
    return any(_under(candidate.casefold(), prefix) for candidate in (resolved, spelled) for prefix in prefixes)


def overlaps(first: Collection[str], second: Collection[str]) -> bool:
    """Whether two scopes overlap: a prefix of one contains a prefix of the other, ignoring case.

    An empty scope claims the whole repository, as a ``.`` prefix does.
    """
    first, second = _scope(first), _scope(second)
    if not first or not second:
        return True
    folded_first = [normalize(one.casefold()) for one in first]
    folded_second = [normalize(other.casefold()) for other in second]
    return any(_under(one, other) or _under(other, one) for one in folded_first for other in folded_second)


# --- Queues -----------------------------------------------------------------------------------


def _records(queue: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    """Each slice id's first record, in queue order."""
    records: dict[str, Mapping[str, Any]] = {}
    for record in queue["slices"]:
        records.setdefault(record["slice_id"], record)
    return records


def closure(queue: Mapping[str, Any], slice_id: str) -> tuple[str, ...]:
    """Every slice *slice_id* depends on, directly or through others, nearest first.

    A dependency the queue doesn't hold is named but leads nowhere. A slice on a cycle reaches itself.
    An id the queue doesn't hold depends on nothing.
    """
    records = _records(queue)
    reached: dict[str, None] = {}
    frontier = [slice_id]
    while frontier:
        following: list[str] = []
        for node in frontier:
            for dependency in records[node]["depends_on"] if node in records else ():
                if dependency not in reached:
                    reached[dependency] = None
                    following.append(dependency)
        frontier = following
    return tuple(reached)


def _shortest_cycle(start: str, edges: Mapping[str, Sequence[str]], members: Collection[str]) -> tuple[str, ...]:
    """The shortest walk from *start* back to it inside *members*, the first in ``depends_on`` order on a tie."""
    parent: dict[str, str] = {start: start}
    frontier = [start]
    while frontier:
        following: list[str] = []
        for node in frontier:
            for dependency in edges[node]:
                if dependency == start:
                    path = [node]
                    while path[-1] != start:
                        path.append(parent[path[-1]])
                    return (start, *reversed(path[:-1]), start)
                if dependency in members and dependency not in parent:
                    parent[dependency] = node
                    following.append(dependency)
        frontier = following
    raise ValueError(f"{start!r} is on no cycle inside its component")  # cycles passes only a cyclic part's slice


def cycles(queue: Mapping[str, Any]) -> list[tuple[str, ...]]:
    """Each ``depends_on`` cycle in *queue*, as the slice ids around it, first and last the same.

    Each strongly connected part of the dependency graph that holds a cycle is reported once, by its
    shortest cycle through its first slice in queue order (a self-dependency is ``(id, id)``), and the
    cycles come in the order of those first slices. A part with several cycles is reported by that one:
    every slice in it is on a cycle, and ``closure`` names the rest. Dependencies the queue doesn't hold
    are left to the integrity check. Linear in slices plus edges: two depth-first passes (Kosaraju),
    then one breadth-first walk inside each cyclic part.
    """
    records = _records(queue)
    order = {slice_id: position for position, slice_id in enumerate(records)}
    edges = {slice_id: [d for d in record["depends_on"] if d in records] for slice_id, record in records.items()}

    finished: list[str] = []
    seen: set[str] = set()
    for root in records:
        if root in seen:
            continue
        seen.add(root)
        stack = [(root, iter(edges[root]))]
        while stack:
            node, successors = stack[-1]
            for successor in successors:
                if successor not in seen:
                    seen.add(successor)
                    stack.append((successor, iter(edges[successor])))
                    break
            else:
                stack.pop()
                finished.append(node)

    dependents: dict[str, list[str]] = {slice_id: [] for slice_id in records}
    for slice_id, dependencies in edges.items():
        for dependency in dependencies:
            dependents[dependency].append(slice_id)
    assigned: set[str] = set()
    found: list[tuple[str, ...]] = []
    for root in reversed(finished):
        if root in assigned:
            continue
        assigned.add(root)
        members = [root]
        pending = [root]
        while pending:
            for dependent in dependents[pending.pop()]:
                if dependent not in assigned:
                    assigned.add(dependent)
                    members.append(dependent)
                    pending.append(dependent)
        start = min(members, key=order.__getitem__)
        if len(members) > 1 or start in edges[start]:
            found.append(_shortest_cycle(start, edges, set(members)))
    return sorted(found, key=lambda cycle: order[cycle[0]])


def _record(queue: Mapping[str, Any], slice_id: str) -> Optional[Mapping[str, Any]]:
    """The first record with *slice_id*, or None."""
    return next((record for record in queue["slices"] if record["slice_id"] == slice_id), None)


def waiting_on(queue: Mapping[str, Any], depends_on: Iterable[str]) -> tuple[str, ...]:
    """The dependencies in *depends_on* that aren't ``done`` in *queue*, in order, as written.

    A dependency the queue doesn't hold isn't done. Each dependency is looked up on its own, so a
    slice with no dependencies costs nothing and one with *d* costs *d* scans, as eligibility always has.
    """
    waiting: list[str] = []
    for dependency in depends_on:
        record = _record(queue, dependency)
        if record is None or record["status"] != "done":
            waiting.append(dependency)
    return tuple(waiting)


def blocked_by(queue: Mapping[str, Any], slice_id: str) -> tuple[str, ...]:
    """The slices *slice_id* is blocked by: its dependencies not yet ``done`` (``blocks``, the inverse of ``depends_on``).

    Empty when every dependency is done, which is when the slice's dependencies are satisfied, or when
    the queue doesn't hold *slice_id*.
    """
    record = _record(queue, slice_id)
    return waiting_on(queue, record["depends_on"]) if record is not None else ()


# --- Proof levels -----------------------------------------------------------------------------


def meets(achieved: str, required: str) -> bool:
    """Whether *achieved* is at or above *required* on the proof ladder.

    Nothing required is always met, and an achieved level off the ladder never meets anything. An
    unknown *required* level ranks as the lowest, so any known level meets it: the queue schema keeps
    an unknown level out of a validated queue.
    """
    if not required:
        return True
    if not achieved or achieved not in PROOF_LADDER:  # "not achieved" first: an empty list isn't hashable
        return False
    return PROOF_LADDER[achieved] >= PROOF_LADDER.get(required, 0)
