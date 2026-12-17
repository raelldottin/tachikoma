from __future__ import annotations

"""Combat report models and serialization."""

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Iterable, Mapping, Optional

try:
    from sdk.pvp.models import EvidenceTier as _PvpEvidenceTier
    from sdk.pvp.models import reject_secret_keys as _reject_secret_keys
except Exception:
    _PvpEvidenceTier = None
    _reject_secret_keys = None

try:
    from sdk.combat.compat.evidence import minimum_evidence_tier as _min_tier_helper
except Exception:
    _min_tier_helper = None

try:
    from sdk.combat.domain.errors import IncompleteMetric as _IncompleteMetric
except Exception:
    _IncompleteMetric = None

if _PvpEvidenceTier is not None:
    EvidenceTier = _PvpEvidenceTier
else:
    class EvidenceTier(str, Enum):
        VERIFIED = "VERIFIED"
        CAPTURED = "CAPTURED"
        STATIC = "STATIC"
        COMMUNITY = "COMMUNITY"
        UNKNOWN = "UNKNOWN"

TIER_RANK = {
    "UNKNOWN": 0,
    "COMMUNITY": 1,
    "STATIC": 2,
    "CAPTURED": 3,
    "VERIFIED": 4,
}


def _tier_value(tier):
    if isinstance(tier, Enum):
        return str(tier.value)
    return str(tier)


def tier_rank(tier):
    return TIER_RANK.get(_tier_value(tier).upper(), 0)


def minimum_evidence_tier(tiers):
    items = list(tiers)
    if not items:
        return EvidenceTier.UNKNOWN
    if _min_tier_helper is not None:
        try:
            return _min_tier_helper(items)
        except Exception:
            pass
    lowest = items[0]
    for t in items[1:]:
        if tier_rank(t) < tier_rank(lowest):
            lowest = t
    try:
        return EvidenceTier(_tier_value(lowest))
    except Exception:
        return lowest


_compute_minimum_evidence_tier = minimum_evidence_tier

UNIT_SECONDS = "seconds"
UNIT_GRID_UNITS = "grid units"
UNIT_TROPHIES = "trophies"
UNIT_NONE = "unitless"


def reject_secret_keys(payload, *args, **kwargs):
    if _reject_secret_keys is not None:
        try:
            _reject_secret_keys(payload)
            return
        except Exception:
            pass
    forbidden = {
        "accesstoken", "refreshtoken", "password", "passwd", "secret", "token",
        "apikey", "api_key", "clientkey", "client_key", "devicekey",
        "device_key", "credentials", "checksum",
    }
    if isinstance(payload, Mapping):
        for key, value in payload.items():
            if str(key).lower() in forbidden:
                raise ValueError("forbidden secret key: %s" % key)
            reject_secret_keys(value)
    elif isinstance(payload, (list, tuple)):
        for item in payload:
            reject_secret_keys(item)


@dataclass(init=False)
class CombatMetric:
    name = ""
    value = None
    unit = UNIT_NONE
    tier = None
    heuristic = False
    label = None

    def __init__(self, name=None, value=None, unit=UNIT_NONE, tier=None,
                 heuristic=False, label=None, **kwargs):
        self.name = name if name is not None else kwargs.get("metric_name", "")
        self.value = value
        self.unit = UNIT_NONE if unit is None else unit
        self.tier = EvidenceTier.UNKNOWN if tier is None else tier
        try:
            self.tier = EvidenceTier(_tier_value(self.tier))
        except Exception:
            pass
        self.heuristic = bool(heuristic)
        self.label = label
        # allow metric_name kw
        if not self.name and "metric_name" in kwargs:
            self.name = kwargs["metric_name"]

    def to_dict(self):
        return {
            "name": self.name,
            "value": self.value,
            "unit": self.unit,
            "tier": _tier_value(self.tier),
            "heuristic": bool(self.heuristic),
            "label": self.label,
        }

    @property
    def is_incomplete(self):
        return self.value is None


Metric = CombatMetric
MetricResult = CombatMetric
CombatMetricResult = CombatMetric

if _IncompleteMetric is not None:
    IncompleteMetric = _IncompleteMetric
else:
    @dataclass(init=False)
    class IncompleteMetric:
        metric_name = ""
        name = ""
        missing_inputs = None
        reason = ""
        value = None
        unit = None
        tier = None
        evidence_tier = None

        def __init__(self, metric_name="", name="", missing_inputs=None, reason="", **kwargs):
            self.metric_name = metric_name or kwargs.get("name", kwargs.get("metric", ""))
            self.name = name or self.metric_name
            self.missing_inputs = list(missing_inputs if missing_inputs is not None else kwargs.get("missing_inputs", kwargs.get("missing", [])) or [])
            self.reason = reason if reason not in (None, "") else kwargs.get("reason", "")
            self.value = None
            self.unit = kwargs.get("unit", None)
            self.tier = kwargs.get("tier", kwargs.get("evidence_tier", None))
            self.evidence_tier = self.tier

        def to_dict(self):
            return {
                "metric_name": self.metric_name or self.name,
                "name": self.name or self.metric_name,
                "missing_inputs": list(self.missing_inputs or []),
                "reason": self.reason,
                "value": None,
                "unit": self.unit,
                "tier": self.tier,
            }

        @property
        def is_incomplete(self):
            return True

try:
    from sdk.combat.domain.errors import IncompleteResult as _IR
    IncompleteResult = _IR
except Exception:
    @dataclass(init=False)
    class IncompleteResult:
        metric_name = ""
        missing_inputs = None
        reason = ""

        def __init__(self, metric_name="", missing_inputs=None, reason=""):
            self.metric_name = metric_name
            self.missing_inputs = list(missing_inputs or [])
            self.reason = reason

        def to_dict(self):
            return {
                "metric_name": self.metric_name,
                "missing_inputs": list(self.missing_inputs or []),
                "reason": self.reason,
            }


def _coerce_metric(item):
    if isinstance(item, CombatMetric):
        return item
    if isinstance(item, Mapping):
        name = item.get("name") or item.get("metric_name") or item.get("metric")
        value = item.get("value", None)
        unit = item.get("unit", UNIT_NONE)
        tier = item.get("tier", item.get("evidence_tier", EvidenceTier.UNKNOWN))
        heuristic = bool(item.get("heuristic", False))
        label = item.get("label", item.get("heuristic_label"))
        return CombatMetric(name=name, value=value, unit=unit, tier=tier,
                           heuristic=heuristic, label=label)
    return item


def _metrics_to_list(metrics):
    if metrics is None:
        return []
    if isinstance(metrics, Mapping):
        out = []
        for key, val in metrics.items():
            if isinstance(val, CombatMetric):
                m = val
                if not m.name:
                    m.name = str(key)
                out.append(m)
            elif isinstance(val, Mapping):
                d = dict(val)
                d.setdefault("name", str(key))
                out.append(_coerce_metric(d))
            else:
                out.append(CombatMetric(name=str(key), value=val))
        return out
    if isinstance(metrics, (list, tuple, set)):
        return [_coerce_metric(m) for m in metrics]
    return [metrics]


def _extract_tiers(report, metrics_list):
    tiers = []
    for m in metrics_list:
        if isinstance(m, CombatMetric):
            tiers.append(m.tier)
        elif isinstance(m, Mapping):
            tiers.append(m.get("tier", m.get("evidence_tier", None)))
        elif hasattr(m, "tier"):
            tiers.append(getattr(m, "tier", None))
        elif hasattr(m, "evidence_tier"):
            tiers.append(getattr(m, "evidence_tier", None))
    for inc in getattr(report, "unknowns", []) or []:
        if isinstance(inc, Mapping):
            if inc.get("tier") is not None:
                tiers.append(inc.get("tier"))
            elif inc.get("evidence_tier") is not None:
                tiers.append(inc.get("evidence_tier"))
        elif hasattr(inc, "tier"):
            t = getattr(inc, "tier", None)
            if callable(t):
                t = t()
            if t is not None:
                tiers.append(t)
        elif hasattr(inc, "evidence_tier"):
            t = getattr(inc, "evidence_tier", None)
            if callable(t):
                t = t()
            if t is not None:
                tiers.append(t)
    return [t for t in tiers if t is not None]


@dataclass(init=False)
class CombatReport:
    engine_version = ""
    data_snapshot_id = ""
    game_version = ""
    schema_version = ""
    metrics = None
    unknowns = None
    assumptions = None
    reasons = None
    minimum_evidence_tier = None
    heuristic_labels = None
    fingerprint = None
    heuristic_warnings = None

    ENGINE_VERSION = ""
    DATA_SNAPSHOT_ID = ""
    GAME_VERSION = ""
    SCHEMA_VERSION = ""

    def __init__(self, engine_version="", data_snapshot_id="", game_version="",
                 schema_version="", metrics=None, unknowns=None, assumptions=None,
                 reasons=None, minimum_evidence_tier=None, heuristic_labels=None,
                 fingerprint=None, heuristic_warnings=None, **kwargs):
        self.engine_version = kwargs.get("engine_version", engine_version)
        self.data_snapshot_id = kwargs.get("data_snapshot_id", data_snapshot_id)
        self.game_version = kwargs.get("game_version", game_version)
        self.schema_version = kwargs.get("schema_version", schema_version)
        self.metrics = _metrics_to_list(metrics)
        self.unknowns = list(unknowns or [])
        self.assumptions = list(assumptions or [])
        self.reasons = list(reasons or [])
        self.heuristic_labels = list(heuristic_labels or [])
        self.heuristic_warnings = list(heuristic_warnings or [])
        self.fingerprint = fingerprint
        # uppercase aliases
        self.ENGINE_VERSION = self.engine_version
        self.DATA_SNAPSHOT_ID = self.data_snapshot_id
        self.GAME_VERSION = self.game_version
        self.SCHEMA_VERSION = self.schema_version
        # merge heuristic warnings
        if self.heuristic_warnings and not self.heuristic_labels:
            self.heuristic_labels = list(self.heuristic_warnings)
        # minimum tier
        if minimum_evidence_tier is None and kwargs.get("minimum_evidence_tier") is None:
            tiers = _extract_tiers(self, self.metrics)
            self.minimum_evidence_tier = _compute_minimum_evidence_tier(tiers)
        else:
            mt = minimum_evidence_tier if minimum_evidence_tier is not None else kwargs.get("minimum_evidence_tier")
            try:
                self.minimum_evidence_tier = EvidenceTier(_tier_value(mt))
            except Exception:
                self.minimum_evidence_tier = mt

    # convenience
    @property
    def engineVersion(self):
        return self.engine_version

    @property
    def dataSnapshotId(self):
        return self.data_snapshot_id

    @property
    def gameVersion(self):
        return self.game_version

    @property
    def schemaVersion(self):
        return self.schema_version

    def to_dict(self):
        reject_secret_keys({
            "engine_version": self.engine_version,
            "data_snapshot_id": self.data_snapshot_id,
            "game_version": self.game_version,
            "schema_version": self.schema_version,
        })
        metrics_out = []
        for m in self.metrics:
            if isinstance(m, CombatMetric):
                metrics_out.append(m.to_dict())
            elif hasattr(m, "to_dict"):
                metrics_out.append(m.to_dict())
            elif isinstance(m, Mapping):
                metrics_out.append(dict(m))
            else:
                metrics_out.append({"value": m})
        payload = {
            "engine_version": self.engine_version,
            "data_snapshot_id": self.data_snapshot_id,
            "game_version": self.game_version,
            "schema_version": self.schema_version,
            "ENGINE_VERSION": self.engine_version,
            "DATA_SNAPSHOT_ID": self.data_snapshot_id,
            "GAME_VERSION": self.game_version,
            "SCHEMA_VERSION": self.schema_version,
            "metrics": metrics_out,
            "unknowns": [self._coerce_unknown(u) for u in (self.unknowns or [])],
            "assumptions": list(self.assumptions or []),
            "reasons": list(self.reasons or []),
            "minimum_evidence_tier": _tier_value(self.minimum_evidence_tier),
            "heuristic_labels": list(self.heuristic_labels or []),
        }
        if self.fingerprint is not None:
            payload["fingerprint"] = self.fingerprint
        reject_secret_keys(payload)
        return payload

    def _coerce_unknown(self, u):
        if hasattr(u, "to_dict"):
            return u.to_dict()
        if isinstance(u, Mapping):
            return dict(u)
        return u

    def to_json(self, indent=2):
        import json
        return json.dumps(self.to_dict(), sort_keys=True, indent=indent, default=str)

    def to_canonical_json(self):
        import json
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))

    def as_dict(self):
        return self.to_dict()

    def serialize(self):
        return self.to_dict()

    def render(self):
        lines = []
        lines.append("# Combat Report")
        lines.append("")
        lines.append("- ENGINE_VERSION: %s" % self.engine_version)
        lines.append("- DATA_SNAPSHOT_ID: %s" % self.data_snapshot_id)
        lines.append("- GAME_VERSION: %s" % self.game_version)
        lines.append("- SCHEMA_VERSION: %s" % self.schema_version)
        lines.append("- minimum_evidence_tier: %s" % _tier_value(self.minimum_evidence_tier))
        lines.append("")
        lines.append("## Metrics")
        for m in self.metrics:
            if isinstance(m, CombatMetric):
                lines.append("- %s: %s %s [%s]%s" % (
                    m.name, m.value, m.unit, _tier_value(m.tier),
                    " (heuristic)" if m.heuristic else ""))
            elif isinstance(m, Mapping):
                lines.append("- %s: %s %s [%s]" % (
                    m.get("name"), m.get("value"), m.get("unit"), m.get("tier")))
            else:
                lines.append("- %s" % m)
        lines.append("")
        lines.append("## Unknowns")
        for u in (self.unknowns or []):
            lines.append("- %s" % u)
        lines.append("")
        lines.append("## Assumptions")
        for a in (self.assumptions or []):
            lines.append("- %s" % a)
        lines.append("")
        lines.append("## Reasons")
        for r in (self.reasons or []):
            lines.append("- %s" % r)
        lines.append("")
        lines.append("## Heuristic labels")
        for h in (self.heuristic_labels or []):
            lines.append("- %s" % h)
        return "\n".join(lines)

    def to_markdown(self):
        return self.render()

    def to_text(self):
        return self.render()

    def stable_hash(self):
        import hashlib
        return hashlib.sha256(self.to_canonical_json().encode("utf-8")).hexdigest()

    def __hash__(self):
        return hash(self.stable_hash())


class ReportSink:
    def _report(self, report):
        if hasattr(report, "render") and callable(getattr(report, "render")):
            try:
                return report.render()
            except Exception:
                pass
        if hasattr(report, "to_text") and callable(getattr(report, "to_text")):
            try:
                return report.to_text()
            except Exception:
                pass
        return str(report)

    def render(self, report, *args, **kwargs):
        return str(self._report(report))

    def sink(self, report, *args, **kwargs):
        return self.render(report)

    def emit(self, report, *args, **kwargs):
        return self.sink(report)

    def write(self, report, *args, **kwargs):
        return self.sink(report)

    def __call__(self, report, *args, **kwargs):
        return self.render(report)

    def render_markdown(self, report, *args, **kwargs):
        return self.render(report)

    def render_text(self, report, *args, **kwargs):
        return self.render(report)

    def render_json(self, report, *args, **kwargs):
        import json
        to_dict = getattr(report, "to_dict", None)
        if callable(to_dict):
            data = to_dict()
        elif hasattr(report, "serialize"):
            data = report.serialize()
        else:
            data = {}
        return json.dumps(data, sort_keys=True, indent=2, default=str)

    def render_dict(self, report, *args, **kwargs):
        to_dict = getattr(report, "to_dict", None)
        if callable(to_dict):
            return dict(to_dict())
        if hasattr(report, "serialize"):
            return dict(report.serialize())
        return {}
