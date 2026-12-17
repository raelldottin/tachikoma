"""Tests for the SPEC-16 (S16-R1) combat import/purity guard.

# Verifies: S16-R1
"""

from __future__ import annotations

import os
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

REPO_ROOT = Path(os.path.abspath(__file__)).parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import combat_import_guard as guard  # noqa: E402


class TestCleanSources(unittest.TestCase):
    def test_clean_module_passes(self):
        src = "import os\nVALUE = os.path.join('a', 'b')\n"
        self.assertEqual(guard.scan(files={"sdk/combat/clean.py": src}), [])

    def test_empty_input_passes(self):
        self.assertEqual(guard.scan(files={}), [])

    def test_real_combat_package_if_present_is_clean(self):
        root = REPO_ROOT
        self.assertEqual(guard.scan(root), [])


class TestForbiddenImports(unittest.TestCase):
    def _scan(self, source):
        return guard.scan(files={"sdk/combat/bad.py": source})

    def test_sdk_client(self):
        res = self._scan("import sdk.client\n")
        self.assertTrue(res)
        self.assertIn("sdk/combat/bad.py:1", res[0])

    def test_requests(self):
        self.assertTrue(self._scan("import requests\n"))

    def test_urllib(self):
        self.assertTrue(self._scan("import urllib.request\n"))

    def test_socket(self):
        self.assertTrue(self._scan("import socket\n"))

    def test_time(self):
        self.assertTrue(self._scan("import time\n"))

    def test_random(self):
        self.assertTrue(self._scan("import random\n"))

    def test_from_import(self):
        self.assertTrue(self._scan("from sdk.client import Client\n"))

    def test_multiple_violations(self):
        src = "import sdk.client\nimport requests\nimport time\n"
        res = self._scan(src)
        self.assertGreaterEqual(len(res), 3)


class TestEnvironmentReads(unittest.TestCase):
    def test_os_environ_access(self):
        src = "import os\nos.environ['X'] = '1'\n"
        res = guard.scan(files={"sdk/combat/bad.py": src})
        self.assertTrue(res)
        self.assertTrue(any("os.environ" in r for r in res))

    def test_os_getenv(self):
        src = "import os\nx = os.getenv('Y')\n"
        res = guard.scan(files={"sdk/combat/bad.py": src})
        self.assertTrue(res)

    def test_from_os_import_environ(self):
        src = "from os import environ\n"
        res = guard.scan(files={"sdk/combat/bad.py": src})
        self.assertTrue(res)


class TestInjectedDeps(unittest.TestCase):
    def test_root_mode_tempdir(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "sdk" / "combat").mkdir(parents=True)
            (root / "sdk" / "combat" / "x.py").write_text("import random\n", encoding="utf-8")
            res = guard.scan(root)
            self.assertEqual(len(res), 1)
            self.assertIn("x.py:1", res[0])

    def test_paths_mode(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "m.py"
            p.write_text("import socket\n", encoding="utf-8")
            res = guard.scan(paths=[p])
            self.assertEqual(len(res), 1)

    def test_enforce_raises(self):
        with self.assertRaises(guard.CombatImportError):
            guard.enforce(files={"sdk/combat/bad.py": "import time\n"})


class TestCLI(unittest.TestCase):
    def test_main_clean(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "sdk" / "combat").mkdir(parents=True)
            (root / "sdk" / "combat" / "ok.py").write_text("x = 1\n", encoding="utf-8")
            code = guard.main(["--root", str(root)])
            self.assertEqual(code, 0)

    def test_main_dirty(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "sdk" / "combat").mkdir(parents=True)
            (root / "sdk" / "combat" / "bad.py").write_text("import random\n", encoding="utf-8")
            code = guard.main(["--root", str(root)])
            self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main()