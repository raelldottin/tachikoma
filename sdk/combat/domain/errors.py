"""Canonical combat domain errors (SPEC-16).

Pure dataclasses and exceptions. No I/O, no network, no clock/RNG/env access.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Optional, Tuple

from sdk.pvp.models import EvidenceTier, PvpInputError, reject_secret_keys


class CombatInputError(PvpInputError):
    """Base error for invalid combat domain input (fail closed)."""


class DataFingerprintError(CombatInputError):
    """Raised when a snapshot fingerprint does not match its version fields."""


class CombatImportError(CombatInputError):
    """Raised by the combat import guard when a forbidden import is found."""


class FitValidationError(CombatInputError):
    """Structured fit-validation failure naming a constraint and an entity."""

    def __init__(
        self,
        constraint: Any = None,
        entity: Any = None,
        message: Optional[str] = None,
        *,
        reason: Optional[str] = None,
        **kwargs: Any,
    ) -> None:
        if constraint is None and "constraint" in kwargs:
            constraint = kwargs.pop("constraint")
        if entity is None and "entity" in kwargs:
            entity = kwargs.pop("entity")
        if message is None:
            message = reason or kwargs.pop("message", None)
        if message is None:
            parts = []
            if constraint is not None:
                parts.append(str(constraint))
            if entity is not None:
                parts.append(str(entity))
            message = ": ".join(parts) if parts else "fit validation failed"
        self.constraint = constraint
        self.entity = entity
        self.reason = message
        super().__init__(message)


def _coerce_tuple(value: Any) -> Tuple[Any, ...]:
    if value is None:
        return ()
    if isinstance(value, tuple):
        return value
    if isinstance(value, list):
        return tuple(value)
    if isinstance(value, str):
        return (value,) if value else ()
    try:
        return tuple(value)
    except TypeError:
        return (value,)


@dataclass(frozen=True, init=False)
class IncompleteMetric:
    """A metric whose required input is missing.

    ``value`` is always ``None``; it is never coerced to zero.
    """

    metric_name: str = ""
    missing_inputs: Tuple[str, ...] = field(default_factory=tuple)
    reason: str = ""
    value: Optional[Any] = None
    unit: Optional[str] = None
    evidence_tier: str = EvidenceTier.UNKNOWN.value

    def __init__(
        self,
        metric_name: Any = None,
        missing_inputs: Any = (),
        reason: str = "",
        *,
        name: Any = None,
        metric: Any = None,
        missing: Any = None,
        inputs: Any = None,
        missing_input: Any = None,
        value: Any = None,
        unit: Optional[str] = None,
        tier: Any = None,
        evidence_tier: Any = None,
        **kwargs: Any,
    ) -> None:
        resolved_name = (
            metric_name
            if metric_name is not None
            else name
            if name is not None
            else metric
            if metric is not None
            else kwargs.get("metric_name", kwargs.get("name", kwargs.get("metric")))
        )
        if resolved_name is None:
            resolved_name = ""
        if missing is not None:
            missing_inputs = missing
        if inputs is not None:
            missing_inputs = inputs
        if missing_input is not None:
            missing_inputs = (missing_input,)
        if isinstance(missing_inputs, str):
            missing_inputs = (missing_inputs,) if missing_inputs else ()
        object.__setattr__(self, "metric_name", str(resolved_name))
        object.__setattr__(self, "missing_inputs", _coerce_tuple(missing_inputs))
        object.__setattr__(self, "reason", "" if reason is None else str(reason) if reason != "" else str(kwargs.get("reason", "")))
        # Allow reason from kwargs if not passed positionally.
        if reason == "" and "reason" in kwargs and kwargs.get("reason") not in (None, ""):
            object.__setattr__(self, "reason", str(kwargs.get("reason")))
        object.__setattr__(self, "value", None)
        object.__setattr__(self, "unit", unit if unit is not None else kwargs.get("unit"))
        resolved_tier = (
            evidence_tier
            if evidence_tier is not None
            else tier
            if tier is not None
            else kwargs.get("evidence_tier", kwargs.get("tier", EvidenceTier.UNKNOWN.value))
        )
        object.__setattr__(self, "evidence_tier", resolved_tier)

    @property
    def name(self) -> str:
        return self.metric_name

    @property
    def metric(self) -> str:
        return self.metric_name

    @property
    def missing(self) -> Tuple[str, ...]:
        return self.missing_inputs

    @property
    def tier(self) -> str:
        return self.evidence_tier


@dataclass(frozen=True, init=False)
class IncompleteResult:
    """A whole calculation that could not be completed."""

    metric_name: str = ""
    missing_inputs: Tuple[str, ...] = field(default_factory=tuple)
    reason: str = ""
    value: Optional[Any] = None
    evidence_tier: str = EvidenceTier.UNKNOWN.value

    def __init__(
        self,
        metric_name: Any = None,
        missing_inputs: Any = (),
        reason: str = "",
        *,
        name: Any = None,
        metric: Any = None,
        missing: Any = None,
        inputs: Any = None,
        value: Any = None,
        tier: Any = None,
        evidence_tier: Any = None,
        **kwargs: Any,
    ) -> None:
        resolved_name = (
            metric_name
            if metric_name is not None
            else name
            if name is not None
            else metric
            if metric is not None
            else kwargs.get("metric_name", kwargs.get("name", kwargs.get("metric", "")))
        )
        if resolved_name is None:
            resolved_name = ""
        if missing is not None:
            missing_inputs = missing
        if inputs is not None:
            missing_inputs = inputs
        if isinstance(missing_inputs, str):
            missing_inputs = (missing_inputs,) if missing_inputs else ()
        resolved_reason = reason
        if resolved_reason in (None, ""):
            resolved_reason = kwargs.get("reason", "")
        if resolved_reason is None:
            resolved_reason = ""
        resolved_tier = (
            evidence_tier
            if evidence_tier is not None
            else tier
            if tier is not None
            else kwargs.get("evidence_tier", kwargs.get("tier", EvidenceTier.UNKNOWN.value))
        )
        object.__setattr__(self, "metric_name", str(resolved_name))
        object.__setattr__(self, "missing_inputs", _coerce_tuple(missing_inputs))
        object.__setattr__(self, "reason", str(resolved_reason))
        object.__setattr__(self, "value", None)
        object.__setattr__(self, "evidence_tier", resolved_tier)

    @property
    def name(self) -> str:
        return self.metric_name

    @property
    def missing(self) -> Tuple[str, ...]:
        return self.missing_inputs

    @property
    def tier(self) -> str:
        return self.evidence_tier


__all__ = [
    "CombatInputError",
    "DataFingerprintError",
    "CombatImportError",
    "FitValidationError",
    "IncompleteMetric",
    "IncompleteResult",
    "reject_secret_keys",
]
__all__.append("PvpInputError")
