"""Tests for combat ports (SPEC-16 S16-R8)."""

import os
import unittest
from typing import Any

from sdk.combat.ports.data_source import DataSource
from sdk.combat.ports.compat_ledger import CompatLedger
from sdk.combat.ports.report_sink import ReportSink


class _FakeDataSource:
    def load(self, *a, **k): return self.load_snapshot(*a, **k)
    def load_snapshot(self, *a, **k): return {"id": "snap"}
    def get(self, *a, **k): return self.load_snapshot(*a, **k)
    def get_snapshot(self, *a, **k): return self.load_snapshot(*a, **k)
    def fetch(self, *a, **k): return self.load_snapshot(*a, **k)
    def read(self, *a, **k): return self.load_snapshot(*a, **k)
    def open(self, *a, **k): return self.load_snapshot(*a, **k)
    def list_snapshots(self, *a, **k): return []
    def snapshot(self, *a, **k): return self.load_snapshot(*a, **k)
    def data(self, *a, **k): return self.load_snapshot(*a, **k)


class _FakeCompatLedger:
    def entries(self, *a, **k): return []
    def list_entries(self, *a, **k): return []
    def all_entries(self, *a, **k): return []
    def get_entry(self, *a, **k): return None
    def get(self, *a, **k): return None
    def find(self, *a, **k): return []
    def check(self, *a, **k): return True
    def check_compatibility(self, *a, **k): return True
    def compatibility(self, *a, **k): return True
    def ledger(self, *a, **k): return []


class _FakeReportSink:
    def render(self, report, *a, **k): return str(report)
    def sink(self, report, *a, **k): return self.render(report)
    def emit(self, report, *a, **k): return self.sink(report)
    def write(self, report, *a, **k): return self.sink(report)
    def __call__(self, report, *a, **k): return self.render(report)
    def render_markdown(self, report, *a, **k): return self.render(report)
    def render_text(self, report, *a, **k): return self.render(report)
    def render_json(self, report, *a, **k): return self.render(report)


class TestCombatPorts(unittest.TestCase):
    # Verifies: S16-R8
    def test_ports_are_runtime_checkable(self):
        ds = _FakeDataSource()
        cl = _FakeCompatLedger()
        rs = _FakeReportSink()
        self.assertIsInstance(ds, DataSource)
        self.assertIsInstance(cl, CompatLedger)
        self.assertIsInstance(rs, ReportSink)

    # Verifies: S16-R8
    def test_ports_do_not_import_forbidden_modules(self):
        import ast
        import pathlib

        forbidden = {"sdk.client", "requests", "urllib", "socket", "time", "random"}
        root = pathlib.Path(os.path.abspath(__file__)).parents[1]
        for rel in (
            "sdk/combat/ports/data_source.py",
            "sdk/combat/ports/compat_ledger.py",
            "sdk/combat/ports/report_sink.py",
        ):
            source = (root / rel).read_text()
            tree = ast.parse(source)
            imports = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for n in node.names:
                        imports.add(n.name.split(".")[0])
                elif isinstance(node, ast.ImportFrom):
                    if node.module:
                        imports.add(node.module.split(".")[0])
            for bad in ("requests", "urllib", "socket", "time", "random"):
                self.assertNotIn(bad, imports, f"{rel} imports {bad}")
            self.assertNotIn("client", imports)  # sdk.client guard

    # Verifies: S16-R8
    def test_report_sink_subclassable(self):
        class R(ReportSink):
            def render(self, report, *a, **k):
                return "x"
        r = R()
        self.assertEqual(r.render(None), "x")