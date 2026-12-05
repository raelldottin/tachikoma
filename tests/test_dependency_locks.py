"""Offline consistency checks of the dependency declarations and their locks.

pyproject.toml declares the runtime pins of requirements.txt and a ``ci`` dependency group. uv.lock resolves them
with hashes, and requirements_lock.txt is the hash-pinned export of uv.lock (default plus ``ci`` group). These tests
only parse the checked-in files with tomllib; they never run uv and never touch the network.
"""

import os
from pathlib import Path
import re
import tomllib
import unittest

ROOT = Path(os.path.abspath(__file__)).parent.parent
PYPROJECT = ROOT / "pyproject.toml"
UV_LOCK = ROOT / "uv.lock"
REQUIREMENTS = ROOT / "requirements.txt"
REQUIREMENTS_LOCK = ROOT / "requirements_lock.txt"

ROOT_PACKAGE = "tachikoma"
REGISTRY = "https://pypi.org/simple"
CI_GROUP = "ci"
# Packages published only as an sdist. Building them hash-pinned is decided later (roadmap Q-11).
SDIST_ONLY_ALLOWLIST = frozenset({"ratelimit"})

REQUIREMENT_LINE = re.compile(r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)==(?P<version>[^\s;\\]+)(?:\s*;[^\\]*)?\s*\\?$")
HASH_LINE = re.compile(r"^\s+--hash=sha256:(?P<digest>[0-9a-f]{64})\s*\\?$")


def normalize(name: str) -> str:
    """PEP 503 name normalization."""
    return re.sub(r"[-_.]+", "-", name).lower()


def split_requirement(requirement: str) -> tuple[str, str]:
    """(normalized name, specifier without spaces) of a simple PEP 508 requirement such as ``idna==3.4``."""
    match = re.match(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(.*?)\s*$", requirement)
    if match is None:
        raise AssertionError(f"unparseable requirement: {requirement!r}")
    return normalize(match[1]), re.sub(r"\s+", "", match[2])


def load_toml(path: Path) -> dict:
    with path.open("rb") as handle:
        return tomllib.load(handle)


def runtime_block(text: str) -> list[str]:
    """The requirement lines of requirements.txt before its first blank or comment line."""
    block = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            break
        block.append(stripped)
    return block


def sha256_digests(entries: list[dict]) -> set[str]:
    digests = set()
    for entry in entries:
        algorithm, _, digest = entry["hash"].partition(":")
        if algorithm != "sha256":
            raise AssertionError(f"unexpected hash algorithm in uv.lock: {entry['hash']}")
        digests.add(digest)
    return digests


def parse_requirements_lock(text: str) -> tuple[dict[str, tuple[str, set[str]]], list[str]]:
    """Map normalized name to (version, sha256 set); also return every line that is neither form."""
    pins: dict[str, tuple[str, set[str]]] = {}
    unexpected = []
    current = None
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        requirement = REQUIREMENT_LINE.match(line)
        hashed = HASH_LINE.match(line)
        if requirement:
            current = normalize(requirement["name"])
            if current in pins:
                unexpected.append(line)
            pins[current] = (requirement["version"], set())
        elif hashed and current is not None:
            pins[current][1].add(hashed["digest"])
        else:
            unexpected.append(line)
    return pins, unexpected


class DependencyLockTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.pyproject = load_toml(PYPROJECT)
        cls.lock = load_toml(UV_LOCK)
        cls.packages = cls.lock.get("package", [])
        cls.by_name: dict[str, list[dict]] = {}
        for package in cls.packages:
            cls.by_name.setdefault(normalize(package["name"]), []).append(package)
        cls.requirements_text = REQUIREMENTS.read_text(encoding="utf-8")
        cls.lock_text = REQUIREMENTS_LOCK.read_text(encoding="utf-8") if REQUIREMENTS_LOCK.is_file() else ""

    def registry_packages(self) -> list[dict]:
        return [package for package in self.packages if normalize(package["name"]) != ROOT_PACKAGE]

    def resolve(self, dependency: dict) -> dict:
        candidates = self.by_name.get(normalize(dependency["name"]), [])
        if "version" in dependency:
            candidates = [package for package in candidates if package["version"] == dependency["version"]]
        self.assertEqual(len(candidates), 1, f"uv.lock has no single entry for {dependency}")
        return candidates[0]

    def default_and_ci_closure(self) -> dict[str, str]:
        """Name to version of every package reachable from the root's default dependencies and its ci group.

        A forked lock (two versions of one package, split by Python version or platform) is not supported yet and
        fails here on purpose, so the export format and these checks get revisited before such a lock lands.
        """
        root = self.resolve({"name": ROOT_PACKAGE})
        pending = list(root.get("dependencies", [])) + list(root.get("dev-dependencies", {}).get(CI_GROUP, []))
        seen: dict[str, str] = {}
        visited_extras: set[tuple[str, str]] = set()
        while pending:
            dependency = pending.pop()
            package = self.resolve(dependency)
            name = normalize(package["name"])
            first_visit = name not in seen
            if not first_visit:
                self.assertEqual(seen[name], package["version"], f"{name} resolves to two versions")
            seen[name] = package["version"]
            if first_visit:
                pending.extend(package.get("dependencies", []))
            for extra in dependency.get("extra", []):
                if (name, extra) not in visited_extras:
                    visited_extras.add((name, extra))
                    pending.extend(package.get("optional-dependencies", {}).get(extra, []))
        return seen

    def test_uv_lock_lists_packages_for_python_311_and_later(self) -> None:
        self.assertEqual(self.lock.get("requires-python"), ">=3.11")
        self.assertTrue(self.registry_packages(), "uv.lock lists no packages, so uv sync builds an empty .venv")
        locked = {normalize(package["name"]) for package in self.packages}
        for requirement in self.pyproject["project"]["dependencies"]:
            name = normalize(re.split(r"[=<>!~;\s\[]", requirement, maxsplit=1)[0])
            self.assertIn(name, locked, f"runtime dependency {name} is not in uv.lock")

    def test_root_is_the_only_non_registry_package(self) -> None:
        roots = [package for package in self.packages if normalize(package["name"]) == ROOT_PACKAGE]
        self.assertEqual(len(roots), 1)
        self.assertEqual(roots[0]["source"], {"virtual": "."})
        for package in self.registry_packages():
            self.assertEqual(package["source"], {"registry": REGISTRY}, package["name"])

    def test_requirements_lock_pins_exactly_the_default_and_ci_resolution(self) -> None:
        pins, _ = parse_requirements_lock(self.lock_text)
        exported = {name: version for name, (version, _) in pins.items()}
        self.assertTrue(exported, "requirements_lock.txt pins no packages")
        self.assertEqual(exported, self.default_and_ci_closure())

    def test_requirements_lock_hashes_equal_uv_lock_hashes(self) -> None:
        pins, _ = parse_requirements_lock(self.lock_text)
        self.assertTrue(pins, "requirements_lock.txt pins no packages")
        for name, (version, digests) in pins.items():
            package = self.resolve({"name": name, "version": version})
            expected = sha256_digests(package.get("wheels", []))
            if "sdist" in package:
                expected |= sha256_digests([package["sdist"]])
            self.assertTrue(expected, f"{name} has no hashes in uv.lock")
            self.assertEqual(digests, expected, name)

    def test_requirements_lock_lines_are_requirements_or_hash_continuations(self) -> None:
        self.assertTrue(self.lock_text.strip(), "requirements_lock.txt is missing or empty")
        _, unexpected = parse_requirements_lock(self.lock_text)
        self.assertEqual(unexpected, [])

    def test_every_package_but_the_allowlist_has_a_wheel(self) -> None:
        self.assertTrue(self.registry_packages(), "uv.lock lists no packages")
        locked = {normalize(package["name"]) for package in self.registry_packages()}
        self.assertLessEqual(SDIST_ONLY_ALLOWLIST, locked, "the allowlist names a package uv.lock does not list")
        for package in self.registry_packages():
            name = normalize(package["name"])
            if name in SDIST_ONLY_ALLOWLIST:
                self.assertIn("sdist", package, name)
                continue
            self.assertTrue(package.get("wheels"), f"{name} has no wheel in uv.lock")

    def test_pyproject_runtime_pins_equal_requirements_txt(self) -> None:
        project = self.pyproject["project"]
        block = runtime_block(self.requirements_text)
        self.assertEqual(len(block), 7, block)
        self.assertEqual(project["dependencies"], block)

    def test_uv_lock_was_resolved_from_the_current_pyproject(self) -> None:
        """A pin changed in pyproject.toml without re-running uv lock leaves stale root metadata in uv.lock."""
        metadata = self.resolve({"name": ROOT_PACKAGE}).get("metadata", {})

        def locked(entries: list[dict]) -> set[tuple[str, str]]:
            return {(normalize(entry["name"]), re.sub(r"\s+", "", entry.get("specifier", ""))) for entry in entries}

        declared = {split_requirement(requirement) for requirement in self.pyproject["project"]["dependencies"]}
        self.assertEqual(locked(metadata.get("requires-dist", [])), declared)
        declared_ci = {split_requirement(requirement) for requirement in self.pyproject["dependency-groups"][CI_GROUP]}
        self.assertEqual(locked(metadata.get("requires-dev", {}).get(CI_GROUP, [])), declared_ci)

    def test_exact_pins_match_the_locked_versions(self) -> None:
        closure = self.default_and_ci_closure()
        requirements = self.pyproject["project"]["dependencies"] + self.pyproject["dependency-groups"][CI_GROUP]
        for name, specifier in map(split_requirement, requirements):
            if specifier.startswith("=="):
                self.assertEqual(closure.get(name), specifier[2:], name)

    def test_pyproject_declares_the_project_ci_group_and_uv_range(self) -> None:
        project = self.pyproject["project"]
        self.assertEqual(project["name"], ROOT_PACKAGE)
        self.assertEqual(project["version"], "0.0.0")
        self.assertEqual(project["requires-python"], ">=3.11")
        self.assertEqual(self.pyproject["dependency-groups"], {CI_GROUP: ["ruff==0.15.5", "PyYAML==6.0.3", "pydantic==2.14.4"]})
        self.assertEqual(self.pyproject["tool"]["uv"]["required-version"], ">=0.13.7,<0.14")
        self.assertEqual(self.pyproject["tool"]["ruff"]["target-version"], "py311")
        self.assertNotIn("build-system", self.pyproject)


if __name__ == "__main__":
    unittest.main()
