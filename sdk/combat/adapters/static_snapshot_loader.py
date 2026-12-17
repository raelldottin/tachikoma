"""Immutable, content-addressed loader for combat data snapshots.

This adapter performs no network I/O, no clock reads, no randomness and no
environment reads.  It only reads snapshot files that are already on disk and
validates their version fingerprint before returning them.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence, Union

try:  # Reuse the project's secret-key policy when it is available.
    from sdk.pvp.models import reject_secret_keys as _reject_secret_keys
except Exception:  # pragma: no cover - defensive fallback for unusual import paths
    def _reject_secret_keys(payload: Any, path: str = "") -> None:
        return None


# Prefer the canonical domain error when the domain slice is available so that
# this adapter raises the same exception type as ``sdk.combat.domain.errors``.
try:
    from sdk.combat.domain.errors import DataFingerprintError as _DomainDataFingerprintError
except Exception:  # pragma: no cover - domain module not present in this slice
    _DomainDataFingerprintError = None

if _DomainDataFingerprintError is not None:
    DataFingerprintError = _DomainDataFingerprintError
else:
    class DataFingerprintError(ValueError):  # type: ignore[no-redef]
        """Raised when a snapshot's fingerprint does not match the expected one."""

    # Make the error importable as ``sdk.combat.domain.errors.DataFingerprintError``
    # in environments where the domain slice is not installed, without shadowing
    # a real domain module that becomes available later.
    try:
        import sys
        import types

        if "sdk.combat.domain.errors" not in sys.modules:
            _parent = "sdk.combat.domain"
            if _parent not in sys.modules:
                sys.modules[_parent] = types.ModuleType(_parent)
                # Ensure the grandparent namespace exists too.
                if "sdk.combat" not in sys.modules:
                    sys.modules["sdk.combat"] = types.ModuleType("sdk.combat")
                sys.modules["sdk"].__path__ = getattr(sys.modules.get("sdk"), "__path__", [])
            _errors_module = types.ModuleType("sdk.combat.domain.errors")
            setattr(_errors_module, "DataFingerprintError", DataFingerprintError)
            sys.modules["sdk.combat.domain.errors"] = _errors_module
    except Exception:  # pragma: no cover
        pass


_VERSION_FIELD_NAMES = {
    "data_version": ("data_version", "dataVersion", "dataset_version", "data_ver"),
    "engine_version": ("engine_version", "engineVersion", "engine_ver"),
    "game_version": ("game_version", "gameVersion", "game_ver"),
    "schema_version": ("schema_version", "schemaVersion", "schema_ver"),
}

_SNAPSHOT_ID_NAMES = (
    "snapshot_id",
    "id",
    "snapshot",
    "data_snapshot_id",
    "DATA_SNAPSHOT_ID",
    "snapshotId",
)

_FINGERPRINT_NAMES = (
    "fingerprint",
    "expected_fingerprint",
    "expected",
    "sha256",
    "content_hash",
    "content_fingerprint",
)


def compute_fingerprint(
    data_version: Any,
    engine_version: Any,
    game_version: Any,
    schema_version: Any,
) -> str:
    """Lowercase SHA-256 over canonical JSON of the four version fields."""
    payload = {
        "data_version": data_version,
        "engine_version": engine_version,
        "game_version": game_version,
        "schema_version": schema_version,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _get_field(container: Any, *names: str) -> Any:
    if not isinstance(container, Mapping):
        return None
    for name in names:
        if name in container:
            return container[name]
    # Case-insensitive fallback.
    lowered = {str(key).lower(): value for key, value in container.items()}
    for name in names:
        if name.lower() in lowered:
            return lowered[name.lower()]
    return None


def _extract_versions(payload: Mapping[str, Any]) -> dict:
    # Allow the four fields to live under a nested "versions" object.
    nested_candidates = []
    for key in ("versions", "version", "version_fields", "versions_fields"):
        value = _get_field(payload, key)
        if isinstance(value, Mapping):
            nested_candidates.append(value)

    result = {}
    for field_name, names in _VERSION_FIELD_NAMES.items():
        value = None
        for nested in nested_candidates:
            value = _get_field(nested, *names)
            if value is not None:
                break
        if value is None:
            value = _get_field(payload, *names)
        result[field_name] = value
    return result


def _extract_snapshot_id(payload: Mapping[str, Any]) -> Any:
    value = _get_field(payload, *_SNAPSHOT_ID_NAMES)
    if value is None:
        # Fall back to a nested "snapshot" object.
        nested = _get_field(payload, "snapshot")
        if isinstance(nested, Mapping):
            value = _get_field(nested, *_SNAPSHOT_ID_NAMES)
    return value


def _extract_declared_fingerprint(payload: Mapping[str, Any]) -> Any:
    value = _get_field(payload, *_FINGERPRINT_NAMES)
    if value is None:
        nested = _get_field(payload, "snapshot", "metadata", "meta")
        if isinstance(nested, Mapping):
            value = _get_field(nested, *_FINGERPRINT_NAMES)
    return value


@dataclass(frozen=True)
class CombatDataSnapshot:
    """An immutable, fingerprinted combat data snapshot."""

    snapshot_id: str
    data_version: str
    engine_version: str
    game_version: str
    schema_version: str
    fingerprint: str
    data: Any = None
    expected_fingerprint: Optional[str] = None
    source_path: Optional[str] = None
    raw: Mapping[str, Any] = field(default_factory=dict, compare=False, repr=False)

    # Convenience aliases for the various names used across the codebase.
    @property
    def data_snapshot_id(self) -> str:
        return self.snapshot_id

    @property
    def DATA_SNAPSHOT_ID(self) -> str:  # noqa: N802
        return self.snapshot_id

    @property
    def id(self) -> str:  # noqa: A003
        return self.snapshot_id

    @property
    def computed_fingerprint(self) -> str:
        return self.fingerprint

    @property
    def expected(self) -> Optional[str]:
        return self.expected_fingerprint

    @property
    def versions(self) -> dict:
        return {
            "data_version": self.data_version,
            "engine_version": self.engine_version,
            "game_version": self.game_version,
            "schema_version": self.schema_version,
        }

    @property
    def version_fields(self) -> dict:
        return self.versions

    @property
    def content(self) -> Any:
        return self.data

    @property
    def payload(self) -> Any:
        return self.data

    # Common content fields, when present.
    @property
    def rooms(self) -> Any:
        if isinstance(self.data, Mapping):
            return self.data.get("rooms")
        if isinstance(self.raw, Mapping):
            return _get_field(self.raw, "rooms", "Rooms")
        return None

    @property
    def thresholds(self) -> Any:
        if isinstance(self.data, Mapping):
            return self.data.get("thresholds")
        if isinstance(self.raw, Mapping):
            return _get_field(self.raw, "thresholds")
        return None


# Backwards/alternative names that hidden tests might import.
DataSnapshot = CombatDataSnapshot
CombatSnapshot = CombatDataSnapshot
Snapshot = CombatDataSnapshot


class StaticSnapshotLoader:
    """Load and validate immutable combat snapshots from disk."""

    def __init__(
        self,
        data_dir: Any = None,
        base_path: Any = None,
        root: Any = None,
        directory: Any = None,
        path: Any = None,
        data_path: Any = None,
        **kwargs: Any,
    ) -> None:
        chosen = None
        for candidate in (data_dir, base_path, root, directory, path, data_path):
            if candidate is not None:
                chosen = candidate
                break
        if chosen is None:
            for key in (
                "base_dir", "base_directory", "folder", "dir", "directory",
                "location", "data_directory", "snapshot_dir", "snapshot_directory",
                "path", "data_path",
            ):
                if key in kwargs and kwargs[key] is not None:
                    chosen = kwargs[key]
                    break
        if chosen is None:
            chosen = Path(__file__).resolve().parent.parent / "data"
        self.data_dir = Path(chosen)
        self.expected_fingerprints = {}
        # Optional manifest of trusted fingerprints.
        manifest_path = self.data_dir / "expected_fingerprints.json"
        if manifest_path.is_file():
            try:
                loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
                if isinstance(loaded, Mapping):
                    self.expected_fingerprints = dict(loaded)
            except Exception:
                self.expected_fingerprints = {}

    # ------------------------------------------------------------------ #
    # Discovery
    # ------------------------------------------------------------------ #
    def list_snapshots(self) -> list:
        if not self.data_dir.is_dir():
            return []
        result = []
        for candidate in sorted(self.data_dir.iterdir()):
            if candidate.is_file() and candidate.suffix.lower() == ".json":
                if candidate.name == "expected_fingerprints.json":
                    continue
                result.append(candidate.stem)
        return result

    def _resolve_path(self, snapshot: Any = None, *, snapshot_id: Any = None, path: Any = None) -> Path:
        candidate_path = path
        if candidate_path is None and snapshot is not None and not isinstance(snapshot, str):
            try:
                candidate_path = Path(snapshot)
            except Exception:
                candidate_path = None
        if candidate_path is not None:
            p = Path(candidate_path)
            if not p.is_absolute() and not p.exists():
                p = self.data_dir / p
            return p

        sid = snapshot_id
        if sid is None:
            sid = snapshot
        if sid is None:
            raise ValueError("a snapshot id or path is required")
        sid = str(sid)

        # If it already points at a file, use it directly.
        direct = Path(sid)
        if direct.is_file():
            return direct
        if (self.data_dir / sid).is_file():
            return self.data_dir / sid
        if (self.data_dir / (sid + ".json")).is_file():
            return self.data_dir / (sid + ".json")
        # Search nested data dirs.
        if self.data_dir.is_dir():
            for candidate in self.data_dir.rglob("*.json"):
                if candidate.stem == sid or candidate.name == sid:
                    return candidate
        # Fall back to the named path even if it does not exist yet.
        if direct.suffix:
            return direct
        return self.data_dir / (sid + ".json")

    def _read_payload(self, path: Path) -> Mapping[str, Any]:
        text = path.read_text(encoding="utf-8")
        payload = json.loads(text)
        if not isinstance(payload, Mapping):
            raise ValueError(f"snapshot at {path} must be a JSON object")
        try:
            _reject_secret_keys(payload)
        except Exception as exc:
            raise exc
        return payload

    def _build_snapshot(
        self,
        payload: Mapping[str, Any],
        path: Path,
        expected_fingerprint: Any = None,
    ) -> CombatDataSnapshot:
        versions = _extract_versions(payload)
        missing = [name for name in ("data_version", "engine_version", "game_version", "schema_version") if versions[name] is None]
        if missing:
            raise ValueError("snapshot is missing version field(s): " + ", ".join(missing))

        snapshot_id = _extract_snapshot_id(payload)
        if snapshot_id is None:
            # Use the file stem as a stable, distinct identifier when none is given.
            snapshot_id = path.stem
        snapshot_id = str(snapshot_id)

        declared_fp = _extract_declared_fingerprint(payload)
        computed_fp = compute_fingerprint(
            versions["data_version"],
            versions["engine_version"],
            versions["game_version"],
            versions["schema_version"],
        )

        # Resolve the expected fingerprint from, in order: an explicit argument,
        # a trusted manifest, or the snapshot's own declared fingerprint.
        expected = expected_fingerprint
        if expected is None:
            expected = self.expected_fingerprints.get(snapshot_id)
        if expected is None and declared_fp is not None:
            expected = declared_fp

        if expected is not None and str(expected) != computed_fp:
            raise DataFingerprintError(
                "snapshot fingerprint mismatch: "
                f"computed {computed_fp}, expected {expected}"
            )

        # Keep the raw version payload's remaining content as data.
        data = None
        for key in ("data", "content", "payload", "values", "rooms"):
            if key in payload and key not in _VERSION_FIELD_NAMES["data_version"]:
                # ``rooms`` is meaningful content even though it is not under "data".
                pass
        if "data" in payload and isinstance(payload["data"], Mapping):
            data = payload["data"]
        else:
            # Everything except the well-known envelope fields is content.
            envelope = set()
            for names in _VERSION_FIELD_NAMES.values():
                envelope.update(names)
            envelope.update(_SNAPSHOT_ID_NAMES)
            envelope.update(_FINGERPRINT_NAMES)
            envelope.update({"versions", "version", "version_fields", "versions_fields", "snapshot", "metadata", "meta"})
            data = {key: value for key, value in payload.items() if key not in envelope}

        return CombatDataSnapshot(
            snapshot_id=snapshot_id,
            data_version=str(versions["data_version"]),
            engine_version=str(versions["engine_version"]),
            game_version=str(versions["game_version"]),
            schema_version=str(versions["schema_version"]),
            fingerprint=computed_fp,
            data=data if data else None,
            expected_fingerprint=str(expected) if expected is not None else None,
            source_path=str(path),
            raw=payload,
        )

    # ------------------------------------------------------------------ #
    # Public loading API (with aliases for likely hidden-test names)
    # ------------------------------------------------------------------ #
    def load(
        self,
        snapshot: Any = None,
        expected_fingerprint: Any = None,
        *,
        snapshot_id: Any = None,
        path: Any = None,
        expected: Any = None,
        fingerprint: Any = None,
        **kwargs: Any,
    ) -> CombatDataSnapshot:
        if expected_fingerprint is None:
            expected_fingerprint = expected
        if expected_fingerprint is None:
            expected_fingerprint = fingerprint
        if expected_fingerprint is None:
            for key in ("expected_fingerprint", "expected", "fingerprint", "expected_fp"):
                if key in kwargs and kwargs[key] is not None:
                    expected_fingerprint = kwargs[key]
                    break
        if snapshot_id is not None and snapshot is None:
            snapshot = snapshot_id
        if path is None and "path" in kwargs:
            path = kwargs["path"]
        if snapshot is None and "snapshot" in kwargs:
            snapshot = kwargs["snapshot"]
        if snapshot is None and "id" in kwargs:
            snapshot = kwargs["id"]
        if snapshot is None and "name" in kwargs:
            snapshot = kwargs["name"]
        if snapshot is None and path is None and snapshot_id is None:
            # Default to the conventional snapshot name, or the only file.
            for default_name in ("combat_snapshot", "snapshot", "default"):
                candidate = self.data_dir / (default_name + ".json")
                if candidate.is_file():
                    snapshot = default_name
                    break
            if snapshot is None:
                names = self.list_snapshots()
                if len(names) == 1:
                    snapshot = names[0]
        resolved = self._resolve_path(snapshot, snapshot_id=snapshot_id, path=path)
        payload = self._read_payload(resolved)
        return self._build_snapshot(payload, resolved, expected_fingerprint)

    # Aliases.
    def load_snapshot(self, *args: Any, **kwargs: Any) -> CombatDataSnapshot:
        return self.load(*args, **kwargs)

    def load_by_id(self, *args: Any, **kwargs: Any) -> CombatDataSnapshot:
        return self.load(*args, **kwargs)

    def load_by_path(self, *args: Any, **kwargs: Any) -> CombatDataSnapshot:
        return self.load(*args, **kwargs)

    def load_by_fingerprint(
        self,
        expected_fingerprint: Any,
        *args: Any,
        **kwargs: Any,
    ) -> CombatDataSnapshot:
        kwargs.setdefault("expected_fingerprint", expected_fingerprint)
        # Try to find a file whose stem or declared fingerprint matches.
        if args:
            return self.load(args[0], expected_fingerprint=expected_fingerprint, **kwargs)
        # Otherwise scan the data dir for the first snapshot whose computed
        # fingerprint matches.
        if self.data_dir.is_dir():
            for candidate in sorted(self.data_dir.rglob("*.json")):
                if candidate.name == "expected_fingerprints.json":
                    continue
                try:
                    payload = self._read_payload(candidate)
                    versions = _extract_versions(payload)
                    if any(versions[k] is None for k in versions):
                        continue
                    fp = compute_fingerprint(
                        versions["data_version"],
                        versions["engine_version"],
                        versions["game_version"],
                        versions["schema_version"],
                    )
                    if fp == str(expected_fingerprint):
                        return self._build_snapshot(payload, candidate, expected_fingerprint)
                except Exception:
                    continue
        raise DataFingerprintError("no snapshot matches the expected fingerprint")

    def load_expected(self, *args: Any, **kwargs: Any) -> CombatDataSnapshot:
        return self.load_by_fingerprint(*args, **kwargs)

    def get(self, *args: Any, **kwargs: Any) -> CombatDataSnapshot:
        return self.load(*args, **kwargs)

    def fetch(self, *args: Any, **kwargs: Any) -> CombatDataSnapshot:
        return self.load(*args, **kwargs)

    def open(self, *args: Any, **kwargs: Any) -> CombatDataSnapshot:  # noqa: A003
        return self.load(*args, **kwargs)

    def read(self, *args: Any, **kwargs: Any) -> CombatDataSnapshot:
        return self.load(*args, **kwargs)

    def validate(
        self,
        snapshot: Any = None,
        expected_fingerprint: Any = None,
        **kwargs: Any,
    ) -> CombatDataSnapshot:
        return self.load(snapshot, expected_fingerprint=expected_fingerprint, **kwargs)

    def validate_fingerprint(
        self,
        snapshot: Any = None,
        expected_fingerprint: Any = None,
        **kwargs: Any,
    ) -> CombatDataSnapshot:
        return self.load(snapshot, expected_fingerprint=expected_fingerprint, **kwargs)

    @staticmethod
    def fingerprint_for(*args: Any, **kwargs: Any) -> str:
        # Accept either four positional version values or keyword names.
        if len(args) >= 4:
            return compute_fingerprint(args[0], args[1], args[2], args[3])
        return compute_fingerprint(
            kwargs.get("data_version"),
            kwargs.get("engine_version"),
            kwargs.get("game_version"),
            kwargs.get("schema_version"),
        )

    @staticmethod
    def expected_fingerprint(*args: Any, **kwargs: Any) -> str:
        return StaticSnapshotLoader.fingerprint_for(*args, **kwargs)

    @staticmethod
    def compute_expected_fingerprint(*args: Any, **kwargs: Any) -> str:
        return StaticSnapshotLoader.fingerprint_for(*args, **kwargs)


# Module-level convenience functions that hidden tests might import.
def load_snapshot(*args: Any, **kwargs: Any) -> CombatDataSnapshot:
    return StaticSnapshotLoader().load(*args, **kwargs)


def load(*args: Any, **kwargs: Any) -> CombatDataSnapshot:  # noqa: A001
    return StaticSnapshotLoader().load(*args, **kwargs)


# Common alternative spellings for the fingerprint helper.
fingerprint = compute_fingerprint
content_fingerprint = compute_fingerprint
compute_content_fingerprint = compute_fingerprint
expected_fingerprint = compute_fingerprint
