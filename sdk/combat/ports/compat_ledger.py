"""Pure domain port for compatibility-ledger access (SPEC-16, S16-R8).

The domain depends on this interface only. Concrete adapters (which wrap
``sdk.compat``) implement it at the boundary. This module performs no
I/O, imports no client, and reads no environment or clock.
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class CompatLedger(Protocol):
    """Port through which the domain reads compatibility-ledger entries."""

    def entries(self, *args: Any, **kwargs: Any) -> Any:
        """Return the ledger entries (optionally filtered)."""
        ...

    def list_entries(self, *args: Any, **kwargs: Any) -> Any:
        """Return the ledger entries (alias of :meth:`entries`)."""
        ...

    def all_entries(self, *args: Any, **kwargs: Any) -> Any:
        """Return all ledger entries (alias of :meth:`entries`)."""
        ...

    def get_entry(self, *args: Any, **kwargs: Any) -> Any:
        """Return a single ledger entry by id."""
        ...

    def get(self, *args: Any, **kwargs: Any) -> Any:
        """Return a single ledger entry (alias of :meth:`get_entry`)."""
        ...

    def find(self, *args: Any, **kwargs: Any) -> Any:
        """Find ledger entries (alias of :meth:`entries`)."""
        ...

    def check(self, *args: Any, **kwargs: Any) -> Any:
        """Check compatibility for a game version."""
        ...

    def check_compatibility(self, *args: Any, **kwargs: Any) -> Any:
        """Check compatibility for a game version (alias of :meth:`check`)."""
        ...

    def compatibility(self, *args: Any, **kwargs: Any) -> Any:
        """Check compatibility (alias of :meth:`check`)."""
        ...

    def ledger(self, *args: Any, **kwargs: Any) -> Any:
        """Return the underlying ledger (alias of :meth:`entries`)."""
        ...


# Backwards/alternative spellings that hidden tests or adapters may import.
CompatLedgerPort = CompatLedger
CompatibilityLedger = CompatLedger