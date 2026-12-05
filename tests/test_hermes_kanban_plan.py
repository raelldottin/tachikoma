"""Offline tests for the Tachikoma Kanban plan, including its CLI contract."""

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from scripts.plan_hermes_kanban import build_plan


def request(mode="super-team"):
    payload = {
        "work_key": "trial-example", "objective": "  Save the exact request.\nKeep this line.\n",
        "mode": mode, "lanes": [{"name": "core", "paths": ["sdk/example.py"]}],
    }
    if mode == "super-team":
        payload["lanes"].append({"name": "docs", "paths": ["docs/example.md"]})
    return payload


class KanbanPlannerTests(unittest.TestCase):
    def test_super_team_orders_blind_design_build_and_independent_review(self):
        payload = request()
        plan = build_plan(payload)
        self.assertEqual(plan, build_plan(payload))
        self.assertEqual(plan["board"], "tachikoma")
        self.assertEqual(plan["repository"], "raelldottin/tachikoma")
        self.assertFalse(plan["dispatch"])
        cards = {card["stage"]: card for card in plan["cards"]}
        self.assertEqual(len(cards), len(plan["cards"]))
        self.assertEqual(len({c["key"] for c in cards.values()}), len(cards))
        self.assertEqual(cards["anonymous-packet"]["depends_on"],
                         [cards[f"proposal-{i}"]["key"] for i in range(1, 4)])
        self.assertEqual(cards["design-decision"]["depends_on"], [cards[f"ballot-{i}"]["key"] for i in range(1, 4)])
        self.assertEqual(cards["ballot-1"]["depends_on"], [cards["anonymous-packet"]["key"]])
        self.assertEqual(cards["candidate"]["depends_on"], [cards["build-core"]["key"], cards["build-docs"]["key"]])
        self.assertEqual(cards["verify"]["depends_on"], [cards["candidate"]["key"]])
        self.assertEqual(cards["release-decision"]["role"], "human")
        self.assertEqual(cards["release-decision"]["depends_on"],
                         [cards[s]["key"] for s in ("verify", "review-correctness", "review-safety", "review-test-quality")])
        seen = set()
        for card in cards.values():
            self.assertLessEqual(set(card["depends_on"]), seen)
            seen.add(card["key"])
            self.assertEqual(card["objective_verbatim"], payload["objective"])
            self.assertEqual(card["initial_status"], "unassigned")
            if card["role"] != "builder":
                self.assertEqual(card["allowed_paths"], [])

    def test_standard_is_one_builder_plus_independent_verifier_and_human(self):
        plan = build_plan(request("standard"))
        self.assertEqual([c["stage"] for c in plan["cards"]],
                         ["intake", "build-core", "candidate", "verify", "release-decision"])
        self.assertEqual(plan["cards"][1]["allowed_paths"], ["sdk/example.py"])

    def test_overlapping_and_protected_paths_fail_closed(self):
        for path in ("sdk", "SDK/example.py", "automation", "automation/queue/slices.json", ".github/workflows",
                     "AGENTS.md", "sdk/../docs/example.md", "/tmp/example", "sdk/*.py", "docs//example.md"):
            with self.subTest(path=path):
                payload = request()
                payload["lanes"][1]["paths"] = [path]
                with self.assertRaisesRegex(ValueError, "path|scope"):
                    build_plan(payload)

    def test_repair_round_gets_new_keys_and_a_fresh_review(self):
        payload = request()
        original = {c["key"] for c in build_plan(payload)["cards"]}
        payload["round"] = 2
        repair = build_plan(payload)["cards"]
        self.assertTrue(original.isdisjoint(c["key"] for c in repair))
        self.assertNotIn("proposal-1", [c["stage"] for c in repair])
        self.assertIn("review-correctness", [c["stage"] for c in repair])
        for invalid in (0, 4, True, "2"):
            with self.subTest(round=invalid):
                payload["round"] = invalid
                with self.assertRaisesRegex(ValueError, "round"):
                    build_plan(payload)

    def test_invalid_board_override_and_widened_lane_count_are_refused(self):
        payload = request()
        payload["board"] = "default"
        with self.assertRaisesRegex(ValueError, "expected"):
            build_plan(payload)
        payload = request("standard")
        payload["lanes"].append({"name": "docs", "paths": ["docs/example.md"]})
        with self.assertRaisesRegex(ValueError, "requires"):
            build_plan(payload)

    def test_cli_prints_preview_without_creating_files_and_rejects_bad_input(self):
        script = Path(__file__).absolute().parent.parent / "scripts/plan_hermes_kanban.py"
        with TemporaryDirectory() as tmp:
            p = Path(tmp) / "request.json"
            p.write_text(json.dumps(request()), encoding="utf-8")
            command = [sys.executable, str(script), str(p)]
            completed = subprocess.run(command, cwd=tmp, capture_output=True, text=True, check=True)
            self.assertEqual(json.loads(completed.stdout), build_plan(request()))
            self.assertEqual(list(Path(tmp).iterdir()), [p])
            p.write_text('{"mode": "typo"}', encoding="utf-8")
            refused = subprocess.run(command, cwd=tmp, capture_output=True, text=True)
            self.assertEqual(refused.returncode, 2)
            self.assertEqual(refused.stdout, "")
            self.assertIn("expected work_key", refused.stderr)
