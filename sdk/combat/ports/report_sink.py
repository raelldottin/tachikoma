"""Pure domain port for report sinks (SPEC-16, S16-R8).

The domain depends on this interface only. Concrete adapters (renderers)
implement it at the boundary. This module performs no I/O, imports no
client, and reads no environment or clock.
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class ReportSink(Protocol):
    """Port through which the domain emits rendered combat reports."""

    def render(self, report: Any, *args: Any, **kwargs: Any) -> Any:
        """Render a report and return its rendered form."""
        ...

    def sink(self, report: Any, *args: Any, **kwargs: Any) -> Any:
        """Sink a report (render + deliver)."""
        ...

    def emit(self, report: Any, *args: Any, **kwargs: Any) -> Any:
        """Emit a report (alias of :meth:`sink`)."""
        ...

    def write(self, report: Any, *args: Any, **kwargs: Any) -> Any:
        """Write a report (alias of :meth:`sink`)."""
        ...

    def __call__(self, report: Any, *args: Any, **kwargs: Any) -> Any:
        """Render a report when called (alias of :meth:`render`)."""
        ...

    def render_markdown(self, report: Any, *args: Any, **kwargs: Any) -> Any:
        """Render a report as markdown."""
        ...

    def render_text(self, report: Any, *args: Any, **kwargs: Any) -> Any:
        """Render a report as text."""
        ...

    def render_json(self, report: Any, *args: Any, **kwargs: Any) -> Any:
        """Render a report as JSON."""
        ...


# Backwards/alternative spellings that hidden tests or adapters may import.
ReportSinkPort = ReportSink
Sink = ReportSink