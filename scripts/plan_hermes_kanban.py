#!/usr/bin/env python3
"""Render a Tachikoma Hermes Kanban plan. Never talks to Hermes or GitHub."""

import argparse
import json
import re
from pathlib import Path


BOARD = "tachikoma"
REPOSITORY = "raelldottin/tachikoma"
KEY = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
PATH = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*(?:/[A-Za-z0-9_][A-Za-z0-9_.-]*)*")
PROTECTED = (".git", ".github", "automation/queue", "automation/handoffs", "AGENTS.md")


def overlaps(left, right):
    left, right = left.casefold(), right.casefold()
    return left == right or left.startswith(right + "/") or right.startswith(left + "/")


def validate(request):
    required = {"work_key", "objective", "mode", "lanes"}
    if not isinstance(request, dict) or not required <= request.keys() or request.keys() - required - {"round"}:
        raise ValueError("expected work_key, objective, mode, lanes, and optional round")
    key = request["work_key"]
    if not isinstance(key, str) or len(key) > 64 or not KEY.fullmatch(key):
        raise ValueError("work_key must be a short lowercase kebab-case identifier")
    objective = request["objective"]
    if not isinstance(objective, str) or not objective.strip() or len(objective) > 12000:
        raise ValueError("objective must be nonblank text of at most 12000 characters")
    mode = request["mode"]
    round_number = request.get("round", 1)
    if type(round_number) is not int or not 1 <= round_number <= 3:
        raise ValueError("round must be 1 through 3; escalate instead of looping past round 3")
    if mode not in ("standard", "super-team"):
        raise ValueError("mode must be standard or super-team")
    lanes = request["lanes"]
    limit = (1, 1) if mode == "standard" else (2, 3)
    if not isinstance(lanes, list) or not limit[0] <= len(lanes) <= limit[1]:
        raise ValueError(f"{mode} requires {limit[0]} to {limit[1]} build lanes")
    lane_keys = set()
    scopes = []
    for lane in lanes:
        if not isinstance(lane, dict) or set(lane) != {"name", "paths"}:
            raise ValueError("each lane requires exactly name and paths")
        name, paths = lane["name"], lane["paths"]
        if not isinstance(name, str) or len(name) > 40 or not KEY.fullmatch(name) or name in lane_keys:
            raise ValueError("lane names must be distinct short lowercase kebab-case identifiers")
        if not isinstance(paths, list) or not paths or len(paths) > 30:
            raise ValueError(f"{name}: provide 1 to 30 explicit file paths or directory prefixes")
        lane_keys.add(name)
        for path in paths:
            if not isinstance(path, str) or not PATH.fullmatch(path):
                raise ValueError(f"{name}: paths must be relative, literal repository paths or directory prefixes")
            if any(overlaps(path, blocked) for blocked in PROTECTED):
                raise ValueError(f"{name}: protected path or ancestor: {path}")
            if any(overlaps(path, previous) for previous in scopes):
                raise ValueError(f"{name}: overlapping write scope: {path}")
            scopes.append(path)
    return key, objective, mode, round_number, lanes


def build_plan(request):
    key, objective, mode, round_number, lanes = validate(request)
    cards = []
    prefix = f"{BOARD}:{key}:r{round_number}:"

    def add(name, role, needs, instructions, paths=()):
        cards.append({
            "key": prefix + name,
            "stage": name,
            "role": role,
            "depends_on": [prefix + need for need in needs],
            "initial_status": "unassigned",
            "objective_verbatim": objective,
            "instructions": instructions,
            "allowed_paths": list(paths),
        })
        return name

    gate = add("intake", "lead", [],
               "Check for an existing card and PR, preserve the request, confirm scope and name the lead. "
               "Do not assign model work or widen scope without approval. For repairs, link prior SHA and findings.")
    if mode == "super-team" and round_number == 1:
        council = [add(f"proposal-{n}", "designer", [gate],
                       "Submit an independent design with evidence and trade-offs. Do not read other drafts.")
                   for n in range(1, 4)]
        packet = add("anonymous-packet", "lead", council,
                     "Remove authorship and model labels; freeze one proposal packet without changing substance.")
        ballots = [add(f"ballot-{n}", "design-voter", [packet],
                       "Independently rank the anonymous options against the agreed rubric. Keep ballots private until collected.")
                   for n in range(1, 4)]
        gate = add("design-decision", "lead", ballots,
                   "Publish rationale, trade-offs, dissent, and approved disjoint lane scopes. "
                   "Hold for a human if the scope or spend changes.")
    builds = [add("build-" + lane["name"], "builder", [gate],
                  "Only this lane may edit its listed paths, in an isolated worktree. "
                  "Return patch or commit SHA, tests and blockers to the lead. Do not push the candidate branch.",
                  lane["paths"]) for lane in lanes]
    candidate = add("candidate", "lead", builds,
                    "Check lane diffs and integrate only approved paths into one draft PR. Freeze its head SHA. "
                    "The lead is the sole integration-branch writer; no direct writes to main.")
    verify = add("verify", "independent-verifier", [candidate],
                 "Use a fresh read-only checkout of the frozen SHA. Run offline checks and report command results "
                 "and exact SHA. If any check fails, stop and send a finding; do not rewrite code or the test oracle.")
    reviews = []
    if mode == "super-team":
        for specialty in ("correctness", "safety", "test-quality"):
            reviews.append(add("review-" + specialty, "reviewer-" + specialty, [verify],
                               "Independently review the frozen SHA and report PASS or BLOCK with evidence. "
                               "Do not edit, approve a stale head, or consume another reviewer's verdict."))
    add("release-decision", "human", [verify, *reviews],
        "Keep the PR in draft until every required check and reviewer passes on its exact head. "
        "A human decides whether to mark ready or merge. A changed SHA invalidates all prior verdicts.")
    return {
        "version": 1, "repository": REPOSITORY, "board": BOARD, "dispatch": False,
        "mode": mode, "round": round_number, "cards": cards,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("request", type=Path, help="JSON work request")
    args = parser.parse_args()
    try:
        plan = build_plan(json.loads(args.request.read_text(encoding="utf-8")))
    except (OSError, UnicodeError, ValueError) as error:
        parser.error(str(error))
    print(json.dumps(plan, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
