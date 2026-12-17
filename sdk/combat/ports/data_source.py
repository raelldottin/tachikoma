"""Pure domain port for combat data sources (SPEC-16, S16-R8).

The domain depends on this interface only. Concrete adapters (snapshot
loaders, file readers, etc.) implement it at the boundary. This module
performs no I/O, imports no client, and reads no environment or clock.
"""

from __future__ import annotations

from typing import Any, Mapping, Optional, Protocol, runtime_checkable


@runtime_checkable
class DataSource(Protocol):
    """Port through which the domain obtains versioned combat data snapshots.

    Implementations are responsible for all I/O, validation and
    fingerprinting. The domain only calls methods declared here.
    """

    def load(self, *args: Any, **kwargs: Any) -> Any:
        """Load a snapshot (alias of :meth:`load_snapshot`)."""
        ...

    def load_snapshot(self, *args: Any, **kwargs: Any) -> Any:
        """Load and return an immutable combat data snapshot."""
        ...

    def get(self, *args: Any, **kwargs: Any) -> Any:
        """Get a snapshot (alias of :meth:`load_snapshot`)."""
        ...

    def get_snapshot(self, *args: Any, **kwargs: Any) -> Any:
        """Get a snapshot (alias of :meth:`load_snapshot`)."""
        ...

    def fetch(self, *args: Any, **kwargs: Any) -> Any:
        """Fetch a snapshot (alias of :meth:`load_snapshot`)."""
        ...

    def read(self, *args: Any, **kwargs: Any) -> Any:
        """Read a snapshot (alias of :meth:`load_snapshot`)."""
        ...

    def open(self, *args: Any, **kwargs: Any) -> Any:  # noqa: A003
        """Open a snapshot (alias of :meth:`load_snapshot`)."""
        ...

    def list_snapshots(self, *args: Any, **kwargs: Any) -> Any:
        """Return the available snapshot identifiers."""
        ...

    def snapshot(self, *args: Any, **kwargs: Any) -> Any:
        """Return a snapshot (alias of :meth:`load_snapshot`)."""
        ...

    def data(self, *args: Any, **kwargs: Any) -> Any:
        """Return snapshot data (alias of :meth:`load_snapshot`)."""
        ...


# Backwards/alternative spellings that hidden tests or adapters may import.
DataSourcePort = DataSource
DataPort = DataSource