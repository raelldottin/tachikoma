"""The telemetry exporter: a no-op unless the resolved settings turn it on (SPEC-006 RA-TEL-002).

``configure`` takes the settings ``telemetry_settings.resolve`` decided and returns a handle whose
``span`` is free when telemetry is off. Off means no SDK import, no file and no connection (UD-1).

When it is on, the Logfire SDK is imported lazily and configured only from those settings:
``send_to_logfire=False`` always (UD-3), no console, no argument inspection, its ``data_dir``
outside the repository, spans only to Boundroom's own exporter for the user's destination, and
metrics only to Boundroom's own in-memory reader, collected once at flush (RA-TEL-010).

A setting someone made for another tool must not send Boundroom's traces anywhere (UD-6), so the
``OTEL_*`` and ``LOGFIRE_*`` variables are hidden from the process environment while the SDK is
configured and the exporters are built. Passing every setting explicitly isn't enough, because
the SDK reads the environment whatever it is given. Logfire (5.6, the pinned version) adds its
own exporter whenever an ``OTEL_EXPORTER_OTLP_*ENDPOINT`` is set and the matching
``OTEL_*_EXPORTER`` is unset or ``otlp``; ``Resource.create`` merges ``OTEL_RESOURCE_ATTRIBUTES``
and ``OTEL_SERVICE_NAME`` into the resource; and the OTLP HTTP exporters merge
``OTEL_EXPORTER_OTLP_*HEADERS`` into their headers. No keyword turns any of these off.
"""

from __future__ import annotations

import contextvars
import json
import os
import re
import secrets
import sys
import tempfile
import threading
import time
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, ContextManager, Generator, Mapping, MutableMapping, Optional, Sequence
from urllib.parse import urlsplit, urlunsplit

from automation.supervisor import egress, sync_pin, telemetry_metrics
from automation.supervisor.telemetry_settings import TelemetrySettings

SERVICE_NAME = "boundroom"
# The resource keys Boundroom sets on every span (RA-TEL-009). File mode writes these and the
# operator's own keys on each line; the rest of the SDK's resource, such as the host name and
# process id, goes only to an OTLP destination, as it always has.
STANDARD_RESOURCE_KEYS = ("service.name", "service.version", "deployment.environment.name")
FLUSH_TIMEOUT_SECONDS = 5
STARTUP_TIMEOUT_SECONDS = 5
# How often otlp mode sends the live instruments while a run lives (start_live), besides each change.
LIVE_EXPORT_SECONDS = 15.0
# How long one live send may take, and how long the flush waits for one in progress before going on.
LIVE_SEND_SECONDS = 2
LIVE_STOP_WAIT_SECONDS = 1.0
LIVE_THREAD = "boundroom-live-metrics"
AMBIENT_PREFIXES = ("OTEL_", "LOGFIRE_")


class TelemetryRefused(Exception):
    """Telemetry was required and can't be enabled; the run must stop before the claim."""


@dataclass
class Telemetry:
    """A handle for one run's telemetry. ``span`` costs nothing when telemetry is off."""

    settings: TelemetrySettings
    run_id: str
    _logfire: Any = None
    _processor: Any = None
    _trace_id: Optional[str] = None
    # Metrics (RA-TEL-010): an in-memory reader collected once, at flush, and written to
    # ``_metrics_path`` in file mode or sent through ``_metric_exporter`` in otlp mode.
    _metric_reader: Any = None
    _metrics_path: Optional[Path] = None
    _metric_exporter: Any = None
    _instruments: dict[str, Any] = field(default_factory=dict)
    _resource_keys: tuple[str, ...] = ()
    # (path, label) pairs: each path reads as its label in string attributes (hide_path).
    _hidden: tuple[tuple[str, str], ...] = ()
    # Live export (start_live): the instruments exported while the run lives, and in otlp mode the
    # thread that exports them on a timer or when woken.
    _live_names: tuple[str, ...] = ()
    _live_thread: Optional[threading.Thread] = None
    _live_stop: threading.Event = field(default_factory=threading.Event, repr=False, compare=False)
    _live_wake: threading.Event = field(default_factory=threading.Event, repr=False, compare=False)
    # Held by each export through the metric exporter: a live one and the final one never overlap.
    _export_lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)
    messages: list[str] = field(default_factory=list)
    # The bounded flush's clock; configure takes another one for tests.
    _clock: Callable[[], float] = field(default=time.monotonic, repr=False, compare=False)

    @property
    def enabled(self) -> bool:
        return self._logfire is not None

    def span(self, name: str, **attributes: Any) -> ContextManager[Any]:
        if self._logfire is None:
            return nullcontext()
        return self._guarded(name, self._shown(attributes))

    def open(self, name: str, context: contextvars.Context, parent: Any = None, **attributes: Any) -> Optional[OpenSpan]:
        """Start a span in *context*, under *parent*, and leave it open until ``close``. None when off.

        A lane's steps run a little at a time, in a context of their own, beside other lanes'
        (SPEC-014), so its span can't be one ``with`` block. *parent* (a span, or an ``OpenSpan``)
        is passed rather than taken from whatever was current when *context* was copied, so a
        lane's span sits under the run's lanes span, and a child lane's under its parent lane's,
        however the lanes interleave. Spans later opened in *context* sit under this one.
        """
        if self._logfire is None:
            return None
        try:
            if parent is not None:
                context.run(_make_current, parent.span if isinstance(parent, OpenSpan) else parent)
            span = context.run(self._logfire.span(name, **self._shown(attributes)).__enter__)
        except Exception:  # noqa: BLE001 - telemetry can't change an outcome
            print(f"telemetry: span {name} was not started", file=sys.stderr)
            return None
        return OpenSpan(span, context)

    def adopt(self, context: contextvars.Context, parent: Any) -> None:
        """Make *parent* (a span, or an ``OpenSpan``) the span that spans opened in *context* sit under; nothing when off."""
        if self._logfire is None or parent is None:
            return
        try:
            context.run(_make_current, parent.span if isinstance(parent, OpenSpan) else parent)
        except Exception:  # noqa: BLE001 - telemetry can't change an outcome
            print("telemetry: a span's parent was not set", file=sys.stderr)

    def close(self, handle: Optional[OpenSpan], error_code: Optional[str] = None, **attributes: Any) -> None:
        """End a span ``open`` started, with *attributes* and, given *error_code*, the ERROR status. Only once."""
        if handle is None or handle.closed or self._logfire is None:
            return
        handle.closed = True
        try:
            self.annotate(handle.span, **attributes)
            if error_code:
                set_error(handle.span, error_code)
            handle.context.run(handle.span.__exit__, None, None, None)
        except Exception:  # noqa: BLE001 - telemetry can't change an outcome
            print("telemetry: a lane span was not ended", file=sys.stderr)

    def hide_path(self, path: Path, label: str) -> None:
        """From now on *path* reads as *label* in every string attribute, as ``without_root`` cuts out the repository.

        ``run_lanes`` hides its lane root this way: a lane's worktree is under the user's state
        directory, which names them, and run_next's reasons quote the worktree a slice ran in.
        """
        spellings = {str(path), str(path.resolve())}  # as given, and as resolved: /var is /private/var on macOS
        # The longest first, so a spelling that contains another is replaced whole.
        self._hidden = (*self._hidden, *((spelling, label) for spelling in sorted(spellings, key=len, reverse=True)))

    def _shown(self, attributes: dict[str, Any]) -> dict[str, Any]:
        if not self._hidden:
            return attributes
        return {key: _shown_value(value, self._hidden) for key, value in attributes.items()}

    @contextmanager
    def _guarded(self, name: str, attributes: dict[str, Any]) -> Generator[Any, None, None]:
        """A span that an exception leaves by its type only.

        The SDK would record an escaping exception's message and stack trace, and put the message
        in the span's status. Either can quote a path, a URL or a token. So the exception is caught
        here, recorded as its class and the function it came from, and raised again unchanged
        once the span has ended.
        """
        escaped: Optional[BaseException] = None
        with self._logfire.span(name, **attributes) as span:
            if self._trace_id is None:
                self._trace_id = trace_id(span)
            try:
                yield span
            except BaseException as error:  # noqa: BLE001 - raised again below, unchanged
                escaped = error
                record_exception(span, error)
        if escaped is not None:
            raise escaped

    def mark(self, name: str, error_code: Optional[str] = None, **attributes: Any) -> None:
        """A span for a step that is over as soon as it is recorded: a selection, a claim, a verdict.

        ``error_code`` marks the step as failed, with that reason code as the span's status.
        """
        if self._logfire is not None:
            with self._logfire.span(name, **self._shown(attributes)) as span:
                if error_code:
                    set_error(span, error_code)

    def annotate(self, span: Any, **attributes: Any) -> None:
        if span is not None and self._logfire is not None:
            for key, value in self._shown(attributes).items():
                span.set_attribute(key, value)

    def fail(self, span: Any, code: str) -> None:
        """Give a span the ERROR status, described by a reason code, never by a message."""
        if span is not None and self._logfire is not None:
            set_error(span, code)

    def metric(self, name: str, value: float = 1, **attributes: Any) -> None:
        """One data point for an instrument in ``telemetry_metrics.CATALOGUE``; nothing when off.

        Attributes outside the instrument's vocabulary are bounded first. A failure to record is
        said on stderr and never raised: telemetry can't change an outcome.
        """
        if self._logfire is None:
            return
        try:
            instrument = telemetry_metrics.BY_NAME[name]
            recorder = self._instruments.get(name)
            if recorder is None:
                make = {
                    "counter": self._logfire.metric_counter,
                    "histogram": self._logfire.metric_histogram,
                    "gauge": self._logfire.metric_gauge,
                }[instrument.kind]
                recorder = self._instruments[name] = make(name, unit=instrument.unit, description=instrument.description)
            bounded = telemetry_metrics.bounded(instrument, attributes)
            if instrument.kind == "counter":
                recorder.add(value, bounded)
            elif instrument.kind == "gauge":
                recorder.set(value, bounded)
            else:
                recorder.record(value, bounded)
        except Exception:  # noqa: BLE001 - a metric must never stop a run
            print(f"telemetry: metric {name} was not recorded", file=sys.stderr)

    def record_run(self, entry: str, outcome: str, seconds: float) -> None:
        """The run counter and the run duration, which every entry point records the same way."""
        self.metric("boundroom.runs", entry=entry, outcome=outcome)
        self.metric("boundroom.run.duration", seconds, entry=entry, outcome=outcome)

    def observe(self, name: str, read: Callable[[], Sequence[tuple[float, Mapping[str, Any]]]]) -> None:
        """Register *read* as the source of an ``observable_gauge``; nothing when off.

        *read* returns (value, attributes) pairs, and is called each time metrics are collected: at
        each live export and at flush, from whichever thread collects. It must only read. Its
        attributes are bounded as ``metric`` bounds them; an error in it records nothing.
        """
        if self._logfire is None:
            return
        try:
            instrument = telemetry_metrics.BY_NAME[name]
            if instrument.kind != "observable_gauge":
                raise ValueError(f"{name} is not an observable gauge")
            from opentelemetry.metrics import Observation  # pyright: ignore[reportMissingImports]  # noqa: PLC0415

            def callback(_options: Any) -> list[Any]:
                try:
                    return [Observation(value, telemetry_metrics.bounded(instrument, attributes)) for value, attributes in read()]
                except Exception:  # noqa: BLE001 - a reading must never stop a collection
                    return []

            self._logfire.metric_gauge_callback(name, [callback], unit=instrument.unit, description=instrument.description)
        except Exception:  # noqa: BLE001 - a metric must never stop a run
            print(f"telemetry: metric {name} was not registered", file=sys.stderr)

    def start_live(self, names: Sequence[str], interval_seconds: float = LIVE_EXPORT_SECONDS) -> None:
        """Export *names* while the run lives, not only once at flush; nothing when off.

        - **otlp:** a daemon thread sends them to the endpoint's ``/v1/metrics`` every
          *interval_seconds*, and as soon as ``live_changed`` wakes it, with the run's headers.
        - **file:** ``live_changed`` appends their current points to the metrics file at once, each
          line with ``"live": true``. Nothing changes between changes, so file mode needs no timer.

        Each export collects every instrument, so cumulative counters are unaffected; only *names*
        are sent or written. The final flush writes everything as before.
        """
        if self._logfire is None or self._metric_reader is None:
            return
        self._live_names = tuple(names)
        if self._metric_exporter is not None and self._live_thread is None:
            self._live_thread = threading.Thread(target=self._live_loop, args=(interval_seconds,), name=LIVE_THREAD, daemon=True)
            self._live_thread.start()

    def live_changed(self) -> None:
        """A live instrument's value changed: write it now in file mode, or wake the otlp thread."""
        if not self._live_names:
            return
        if self._live_thread is not None:
            self._live_wake.set()
        elif self._metrics_path is not None:
            self.export_live()

    def export_live(self, *, quiet: bool = False) -> bool:
        """Export the live instruments' current points once. False when that failed: said unless *quiet*, never raised."""
        with self._export_lock:
            return self._export_live(quiet=quiet)

    def _export_live(self, *, quiet: bool, abandon: Optional[threading.Event] = None) -> bool:
        """``export_live``'s work, under the export lock. Collected points are dropped, not sent, once *abandon* is set."""
        reader, names = self._metric_reader, self._live_names
        if reader is None or not names:
            return True
        try:
            data = live_data(reader.get_metrics_data(), names)
            if abandon is not None and abandon.is_set():
                return True  # the flush has begun: the final export sends the newer value
            if self._metrics_path is not None:
                records = [
                    record | {"live": True} for record in metric_records(data, self.run_id, self._trace_id, self._resource_keys)
                ]
                if records:
                    self._metrics_path.parent.mkdir(parents=True, exist_ok=True)
                    with self._metrics_path.open("a", encoding="utf-8") as handle:
                        for record in records:
                            handle.write(json.dumps(record, sort_keys=True, default=str) + "\n")
                return True
            if self._metric_exporter is None or data is None:
                return True
            from opentelemetry.sdk.metrics.export import MetricExportResult  # pyright: ignore[reportMissingImports]  # noqa: PLC0415

            sent = self._metric_exporter.export(data, timeout_millis=LIVE_SEND_SECONDS * 1000) == MetricExportResult.SUCCESS
        except Exception:  # noqa: BLE001 - an exporter failure never changes a verdict or exit code
            sent = False
        if not sent and not quiet:
            print("telemetry: a live metrics export failed; later ones will try again", file=sys.stderr)
        return sent

    def _live_loop(self, interval_seconds: float) -> None:
        failed = False  # said once: a dead endpoint isn't said again at every interval
        while not self._live_stop.is_set():
            self._live_wake.wait(interval_seconds)
            self._live_wake.clear()
            if self._live_stop.is_set():
                return
            with self._export_lock:
                if self._live_stop.is_set():
                    return
                failed = not self._export_live(quiet=failed, abandon=self._live_stop) or failed

    def _stop_live(self, deadline: float) -> None:
        thread, self._live_thread = self._live_thread, None
        self._live_names = ()
        if thread is not None:
            self._live_stop.set()
            self._live_wake.set()
            # A send in progress has LIVE_SEND_SECONDS; the flush waits at most a second of its budget for it.
            thread.join(timeout=min(LIVE_STOP_WAIT_SECONDS, max(0.0, deadline - self._clock())))

    def flush(self) -> bool:
        """Flush for at most five seconds in all, then drop what's left and say so (bounded flush).

        A live export thread is stopped first. Spans go next. Metrics are collected once more and
        get whatever time the spans left.
        """
        deadline = self._clock() + FLUSH_TIMEOUT_SECONDS
        self._stop_live(deadline)
        flushed = True
        if self._processor is not None:
            # Logfire 5.6 holds finished spans in its own pipeline until Logfire flushes, so
            # flushing only Boundroom's processor would write nothing. Logfire's flush reaches
            # every processor, Boundroom's included; the second flush gets whatever time is left.
            if self._logfire is not None:
                self._logfire.force_flush(timeout_millis=FLUSH_TIMEOUT_SECONDS * 1000)
            remaining = max(0, int((deadline - self._clock()) * 1000))
            flushed = bool(self._processor.force_flush(timeout_millis=remaining))
            if not flushed:
                print(f"telemetry: flush did not finish within {FLUSH_TIMEOUT_SECONDS}s; the rest was dropped", file=sys.stderr)
            self._processor.shutdown()
            self._processor = None
        if self._metric_reader is not None:
            flushed = self._flush_metrics(deadline) and flushed
        return flushed

    def _flush_metrics(self, deadline: float) -> bool:
        # A live export still sending holds the exporter; the final export waits for it, within the budget.
        if not self._export_lock.acquire(timeout=max(0.0, deadline - self._clock())):
            print("telemetry: a live metrics export was still sending; the final metrics were dropped", file=sys.stderr)
            return False
        try:
            return self._flush_metrics_locked(deadline)
        finally:
            self._export_lock.release()

    def _flush_metrics_locked(self, deadline: float) -> bool:
        reader, self._metric_reader = self._metric_reader, None
        exporter, self._metric_exporter = self._metric_exporter, None
        try:
            data = reader.get_metrics_data()
            records = list(metric_records(data, self.run_id, self._trace_id, self._resource_keys))
            if not records:
                return True
            if self._metrics_path is not None:
                self._metrics_path.parent.mkdir(parents=True, exist_ok=True)
                with self._metrics_path.open("a", encoding="utf-8") as handle:
                    for record in records:
                        handle.write(json.dumps(record, sort_keys=True, default=str) + "\n")
                return True
            if exporter is None:
                return True
            remaining = deadline - self._clock()
            if remaining <= 0:
                print("telemetry: no time was left to send metrics; they were dropped", file=sys.stderr)
                return False
            from opentelemetry.sdk.metrics.export import MetricExportResult  # pyright: ignore[reportMissingImports]  # noqa: PLC0415

            sent = exporter.export(data, timeout_millis=remaining * 1000) == MetricExportResult.SUCCESS
            if not sent:
                print("telemetry: the endpoint didn't take the metrics; they were dropped", file=sys.stderr)
            return sent
        except Exception:  # noqa: BLE001 - an exporter failure never changes a verdict or exit code
            print("telemetry: metrics could not be written; they were dropped", file=sys.stderr)
            return False
        finally:
            if exporter is not None:
                exporter.shutdown()


@dataclass
class OpenSpan:
    """A span ``Telemetry.open`` started in a context of its own; ``Telemetry.close`` ends it there."""

    span: Any
    context: contextvars.Context
    closed: bool = False


def _make_current(span: Any) -> None:
    """Make *span* the current span of the context this runs in. Logfire's span wraps the SDK's in ``_span``."""
    from opentelemetry import context, trace  # pyright: ignore[reportMissingImports]  # noqa: PLC0415 - only reached when telemetry is on

    context.attach(trace.set_span_in_context(getattr(span, "_span", None) or span))


def _without_hidden(text: str, hidden: Sequence[tuple[str, str]]) -> str:
    for path, label in hidden:
        text = text.replace(path, label)
    return text


def _shown_value(value: Any, hidden: Sequence[tuple[str, str]]) -> Any:
    """A string, or each string of a list or tuple, with the hidden paths replaced; anything else as it is."""
    if isinstance(value, str):
        return _without_hidden(value, hidden)
    if isinstance(value, (list, tuple)):
        return type(value)(_without_hidden(item, hidden) if isinstance(item, str) else item for item in value)
    return value


def configure(
    settings: TelemetrySettings,
    *,
    repo_root: Path,
    run_id: str,
    service_version: str = "",
    outside: Sequence[Path] = (),
    clock: Callable[[], float] = time.monotonic,
) -> Telemetry:
    """Build the run's telemetry handle. Raises TelemetryRefused only when ``required`` is set.

    ``outside`` names more checkouts ``file_dir`` must stay out of. The sync tool writes into a
    consumer but reads a canonical source that must stay clean for its provenance check, so a
    spans file in either would break the next run. ``clock`` is the bounded flush's clock.
    """
    handle = Telemetry(settings=settings, run_id=run_id, _clock=clock)
    if not settings.enabled:
        return handle
    try:
        # An OTLP exporter reads OTEL_EXPORTER_OTLP_* (headers, certificates, compression) when it
        # is built and its argument is empty, so the ambient settings are hidden here too (UD-6).
        with _hidden_ambient_settings(os.environ):
            processor, data_dir = _exporter(settings, (repo_root, *outside), run_id)
            metric_exporter, note = (None, "") if settings.mode == "file" else _otlp_metric_exporter(settings)
        if settings.required:
            _startup_check(settings)
        logfire = _import_logfire()
        reader = _metric_reader()
        handle._resource_keys = (*STANDARD_RESOURCE_KEYS, *sorted(settings.resource_attributes))
        if settings.mode == "file":
            handle._metrics_path = Path(str(settings.file_dir)) / f"{run_id}.metrics.jsonl"
        handle._metric_exporter = metric_exporter
        if note:
            handle.messages.append(note)
        with _hidden_ambient_settings(os.environ):
            handle._logfire = logfire.configure(
                local=True,
                send_to_logfire=False,
                console=False,
                # Only Boundroom's own reader: nothing is exported on a timer, and no reader for
                # the ambient OTEL_* settings is added, because they are hidden here (UD-6).
                metrics=logfire.MetricsOptions(additional_readers=[reader], views=_metric_views(logfire)),
                inspect_arguments=False,
                service_name=SERVICE_NAME,
                service_version=service_version or UNKNOWN_VERSION,
                environment=settings.environment,
                resource_attributes=dict(settings.resource_attributes),
                data_dir=data_dir,
                additional_span_processors=[processor],
                distributed_tracing=False,
            )
        handle._processor = processor
        handle._metric_reader = reader
    except egress.EgressRefused as error:
        # resolve() already turns otlp off when offline; this is the chokepoint's own refusal.
        if settings.required:
            raise TelemetryRefused(f"{error}; refusing to start because telemetry is required") from error
        handle.messages.append(f"telemetry: {error}; continuing with telemetry off")
    except _Unavailable as error:
        if settings.required:
            raise TelemetryRefused(f"{error}; refusing to start because telemetry is required") from error
        handle.messages.append(f"{error}; continuing with telemetry off")
    return handle


class _Unavailable(Exception):
    pass


def _import_logfire() -> Any:
    try:
        import logfire  # pyright: ignore[reportMissingImports]  # noqa: PLC0415 - imported only when telemetry is on (UD-1)
    except ImportError as error:
        raise _Unavailable("telemetry: the logfire package isn't installed (pip install 'boundroom[telemetry]')") from error
    return logfire


@contextmanager
def _hidden_ambient_settings(environ: MutableMapping[str, str]) -> Generator[None, None, None]:
    """``environ`` without its ``OTEL_*`` and ``LOGFIRE_*`` variables, which come back afterwards.

    The callers pass the process environment, because that is what the SDK reads (the module
    docstring says where).
    """
    hidden = {key: environ.pop(key) for key in list(environ) if key.startswith(AMBIENT_PREFIXES)}
    try:
        yield
    finally:
        environ.update(hidden)


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _exporter(settings: TelemetrySettings, roots: Sequence[Path], run_id: str) -> tuple[Any, str]:
    """The span processor for the user's destination, and a Logfire data_dir outside the repository."""
    try:
        from opentelemetry.sdk.trace.export import BatchSpanProcessor  # pyright: ignore[reportMissingImports]  # noqa: PLC0415
    except ImportError as error:
        raise _Unavailable("telemetry: the opentelemetry SDK isn't installed (pip install 'boundroom[telemetry]')") from error
    if settings.mode == "file":
        file_dir = Path(str(settings.file_dir))
        if not file_dir.is_absolute():
            raise _Unavailable(f"telemetry: file_dir must be an absolute path, not {file_dir}")
        if any(_inside(file_dir, root) for root in roots):
            # A write there would dirty the worktree and break the clean stop.
            raise _Unavailable("telemetry: file_dir must be outside the repository")
        resource_keys = (*STANDARD_RESOURCE_KEYS, *sorted(settings.resource_attributes))
        exporter = json_lines_exporter(file_dir / f"{run_id}.spans.jsonl", resource_keys=resource_keys)
        return BatchSpanProcessor(exporter), str(file_dir / ".logfire")
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter  # pyright: ignore[reportMissingImports]  # noqa: PLC0415

    endpoint = egress.guard_egress("telemetry", traces_url(str(settings.endpoint)))
    exporter = OTLPSpanExporter(endpoint=endpoint, headers=dict(settings.headers))
    return BatchSpanProcessor(exporter), tempfile.mkdtemp(prefix="boundroom-logfire-")


def traces_url(endpoint: str) -> str:
    """OTLP over HTTP takes the traces path; a bare host gets the standard one."""
    parts = urlsplit(endpoint)
    if parts.path in ("", "/"):
        return urlunsplit((parts.scheme, parts.netloc, "/v1/traces", parts.query, ""))
    return endpoint


def metrics_url(endpoint: str) -> Optional[str]:
    """The metrics path beside the traces one: a bare host gets ``/v1/metrics``, and a path ending
    in ``/v1/traces`` gets ``/v1/metrics`` in its place. Any other path names a traces URL whose
    metrics URL Boundroom can't know, so None."""
    parts = urlsplit(endpoint)
    if parts.path in ("", "/"):
        path = "/v1/metrics"
    elif parts.path.rstrip("/").endswith("/v1/traces"):
        path = parts.path.rstrip("/")[: -len("/v1/traces")] + "/v1/metrics"
    else:
        return None
    return urlunsplit((parts.scheme, parts.netloc, path, parts.query, ""))


def _metric_reader() -> Any:
    try:
        from opentelemetry.sdk.metrics.export import InMemoryMetricReader  # pyright: ignore[reportMissingImports]  # noqa: PLC0415
    except ImportError as error:
        raise _Unavailable("telemetry: the opentelemetry SDK isn't installed (pip install 'boundroom[telemetry]')") from error
    return InMemoryMetricReader()


def _metric_views(logfire: Any) -> list[Any]:
    """Logfire's default views, with its exponential histogram replaced by explicit duration buckets.

    Only the exponential view is dropped, so any other default view, such as one that drops a
    noisy instrument, is kept. The duration buckets apply only to the catalogue's instruments,
    which are all in seconds; any other histogram gets the SDK's default buckets.
    """
    from opentelemetry.sdk.metrics import Histogram  # pyright: ignore[reportMissingImports]  # noqa: PLC0415
    from opentelemetry.sdk.metrics.view import (  # pyright: ignore[reportMissingImports]  # noqa: PLC0415
        ExplicitBucketHistogramAggregation,
        ExponentialBucketHistogramAggregation,
        View,
    )

    kept = [
        view
        for view in logfire.MetricsOptions.DEFAULT_VIEWS
        if not isinstance(getattr(view, "_aggregation", None), ExponentialBucketHistogramAggregation)
    ]
    buckets = ExplicitBucketHistogramAggregation(boundaries=telemetry_metrics.DURATION_BUCKETS_SECONDS)
    return [*kept, View(instrument_type=Histogram, instrument_name="boundroom.*", aggregation=buckets)]


def _otlp_metric_exporter(settings: TelemetrySettings) -> tuple[Any, str]:
    """The OTLP/HTTP metric exporter for the user's endpoint, with the same headers as traces."""
    url = metrics_url(str(settings.endpoint))
    if url is None:
        return None, "telemetry: the endpoint names a traces path, so metrics aren't sent; give a bare endpoint for both"
    from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter  # pyright: ignore[reportMissingImports]  # noqa: PLC0415

    endpoint = egress.guard_egress("telemetry", url)
    return OTLPMetricExporter(endpoint=endpoint, headers=dict(settings.headers), timeout=FLUSH_TIMEOUT_SECONDS), ""


def live_data(data: Any, names: Sequence[str]) -> Any:
    """*data*, the SDK's collected metrics, with only the instruments *names* lists; None when none is there."""
    if data is None:
        return None
    from opentelemetry.sdk.metrics.export import MetricsData, ResourceMetrics, ScopeMetrics  # pyright: ignore[reportMissingImports]  # noqa: PLC0415

    kept = []
    for resource_metrics in data.resource_metrics:
        scopes = [
            ScopeMetrics(scope=scope.scope, metrics=metrics, schema_url=scope.schema_url)
            for scope in resource_metrics.scope_metrics
            if (metrics := [metric for metric in scope.metrics if metric.name in names])
        ]
        if scopes:
            kept.append(
                ResourceMetrics(resource=resource_metrics.resource, scope_metrics=scopes, schema_url=resource_metrics.schema_url)
            )
    return MetricsData(resource_metrics=kept) if kept else None


def metric_records(data: Any, run_id: str, trace: Optional[str], resource_keys: Sequence[str]) -> Generator[dict, None, None]:
    """One JSON object per data point of a catalogued instrument, for the metrics file.

    A counter or a gauge gives its ``value``; a histogram gives its ``count``, ``sum``, ``min`` and ``max``.
    """
    if data is None:
        return
    for resource_metrics in data.resource_metrics:
        attributes = dict(resource_metrics.resource.attributes)
        resource = {key: attributes[key] for key in resource_keys if key in attributes}
        for scope_metrics in resource_metrics.scope_metrics:
            for metric in scope_metrics.metrics:
                instrument = telemetry_metrics.BY_NAME.get(metric.name)
                if instrument is None:
                    continue
                for point in metric.data.data_points:
                    record: dict[str, Any] = {
                        "name": metric.name,
                        "kind": instrument.kind,
                        "unit": metric.unit,
                        "attributes": dict(point.attributes or {}),
                        "time_unix_nano": point.time_unix_nano,
                        "run_id": run_id,
                        "trace_id": trace,
                        "resource": resource,
                    }
                    if instrument.kind in telemetry_metrics.SINGLE_VALUE_KINDS:
                        record["value"] = point.value
                    else:
                        record["histogram"] = {"count": point.count, "sum": point.sum, "min": point.min, "max": point.max}
                    yield record


def _startup_check(settings: TelemetrySettings) -> None:
    """With ``required``, prove the destination works before anything is claimed."""
    if settings.mode == "file":
        file_dir = Path(str(settings.file_dir))
        try:
            file_dir.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=file_dir):
                pass
        except OSError as error:
            raise TelemetryRefused(f"telemetry: file_dir {file_dir} isn't writable: {error.strerror}") from error
        return
    import urllib.error  # noqa: PLC0415 - only a required otlp run probes its endpoint
    import urllib.request  # noqa: PLC0415

    url = egress.guard_egress("telemetry", traces_url(str(settings.endpoint)))
    request = urllib.request.Request(url, method="POST", data=b"", headers=dict(settings.headers))
    try:
        urllib.request.urlopen(request, timeout=STARTUP_TIMEOUT_SECONDS).close()
    except urllib.error.HTTPError:
        return  # it answered; an empty request may well be rejected
    except (urllib.error.URLError, OSError) as error:
        host = urlsplit(str(settings.endpoint)).hostname
        raise TelemetryRefused(f"telemetry: the endpoint at {host} didn't answer") from error


def json_lines_exporter(path: Path, resource_keys: Sequence[str] = STANDARD_RESOURCE_KEYS) -> Any:
    """A span exporter that writes each finished span as one JSON line, to the user's file only.

    The class is built here rather than at module level, so importing this module loads no
    OpenTelemetry code while telemetry is off (UD-1).
    """
    from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult  # pyright: ignore[reportMissingImports]  # noqa: PLC0415

    class JsonLinesExporter(SpanExporter):
        def export(self, spans: Sequence[Any]) -> SpanExportResult:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("a", encoding="utf-8") as handle:
                    for span in spans:
                        handle.write(json.dumps(_span_record(span, resource_keys), sort_keys=True, default=str) + "\n")
            except OSError:
                return SpanExportResult.FAILURE
            return SpanExportResult.SUCCESS

    return JsonLinesExporter()


def _span_record(span: Any, resource_keys: Sequence[str] = STANDARD_RESOURCE_KEYS) -> dict[str, Any]:
    context = span.get_span_context()
    parent = span.parent
    resource = dict(span.resource.attributes) if getattr(span, "resource", None) is not None else {}
    return {
        "name": span.name,
        "trace_id": f"{context.trace_id:032x}",
        "span_id": f"{context.span_id:016x}",
        "parent_span_id": f"{parent.span_id:016x}" if parent is not None else None,
        "start_time_unix_nano": span.start_time,
        "end_time_unix_nano": span.end_time,
        "status": span.status.status_code.name,
        "status_description": span.status.description,
        "attributes": dict(span.attributes or {}),
        "events": [{"name": event.name, "attributes": dict(event.attributes or {})} for event in span.events],
        "resource": {key: resource[key] for key in resource_keys if key in resource},
    }


# A status description is a reason code: lower case and short, optionally followed by an
# exception's class name (``exception:ValueError``). Never a message, path or URL.
_REASON_CODE = re.compile(r"^[a-z][a-z0-9_.-]{0,31}(:[A-Za-z_][A-Za-z0-9_]{0,63})?$")
# Verdicts that end a slice without its work being accepted. ``failed`` is run_next's own stop
# before an evaluation; ``reject`` is evaluate_handoff's.
ERROR_VERDICTS = frozenset({"failed", "stop_failed", "stop_blocked", "reject"})


def reason_code(code: str) -> str:
    """``code`` when it has the shape of a reason code, otherwise the plain word ``error``."""
    return code if _REASON_CODE.match(code) else "error"


def set_error(span: Any, code: str) -> None:
    """The ERROR status with a reason code as its description (SPEC-006 span status)."""
    from opentelemetry.trace import Status, StatusCode  # pyright: ignore[reportMissingImports]  # noqa: PLC0415 - only reached when telemetry is on

    span.set_status(Status(StatusCode.ERROR, reason_code(code)))


def exception_type(error: BaseException) -> str:
    kind = type(error)
    return kind.__qualname__ if kind.__module__ == "builtins" else f"{kind.__module__}.{kind.__qualname__}"


def exception_where(error: BaseException) -> str:
    """The module and function the exception was raised in. No file path and no line text."""
    trace = error.__traceback__
    if trace is None:
        return "unknown"
    while trace.tb_next is not None:
        trace = trace.tb_next
    frame = trace.tb_frame
    return f"{frame.f_globals.get('__name__', 'unknown')}.{frame.f_code.co_name}"


def record_exception(span: Any, error: BaseException) -> None:
    """Record an exception by its class and where it was raised, never by its message or stack."""
    span.add_event("exception", {"exception.type": exception_type(error), "boundroom.exception.where": exception_where(error)})
    set_error(span, f"exception:{type(error).__name__}")


def verdict_error(verdict: Optional[str]) -> Optional[str]:
    """The verdict as the span's reason code when it is a failure or a block, else None."""
    return verdict if verdict in ERROR_VERDICTS else None


def without_root(text: Optional[str], repo_root: Path) -> Optional[str]:
    """A reason with the repository's absolute path cut out, so a span never records where the
    checkout lives on someone's machine, which names them."""
    if not text:
        return text
    root = str(repo_root.resolve())
    return text.replace(root + "/", "").replace(root, ".")


def new_run_id(now: Optional[datetime] = None) -> str:
    """A run id that sorts by time and can't collide between two runs started in the same second.

    ``now`` is the time it names, converted to UTC, so give it a time zone (a naive datetime is
    read as local time); the current time when it isn't given.
    """
    moment = now.astimezone(timezone.utc) if now is not None else datetime.now(timezone.utc)
    return f"{moment.strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(4)}"


# Boundroom's own release version. The sync doesn't deliver it, so a consumer's copy has none; the
# consumer's pyproject and git commit are the consumer's, never Boundroom's.
VERSION_FILE = "plugins/boundroom/plugin.json"
# Given to the SDK when nothing names Boundroom's version: without a value it would label the
# spans with the git commit of the repository it runs in, which in a consumer is the consumer's.
UNKNOWN_VERSION = "unknown"


def version(repo_root: Path) -> str:
    """Boundroom's version: its plugin manifest's, else the commit a consumer's lock pins, else unknown."""
    try:
        value = json.loads((repo_root / VERSION_FILE).read_text(encoding="utf-8"))["version"]
    except (OSError, ValueError, KeyError, TypeError):
        value = None
    if isinstance(value, str) and value:
        return value
    return sync_pin.pinned_commit(repo_root) or UNKNOWN_VERSION


def trace_id(span: Any) -> Optional[str]:
    """The trace id of the run's root span, for the decision report; None when telemetry is off."""
    if span is None:
        return None
    return f"{span.get_span_context().trace_id:032x}"


# The variables Claude Code reads to export its own telemetry. If the user exported any of them,
# they chose their runner's telemetry themselves: Boundroom then sets none of these, so it never
# adds to or redirects a choice the user made (UD-9).
RUNNER_DESTINATION_VARIABLES = (
    "CLAUDE_CODE_ENABLE_TELEMETRY",
    "CLAUDE_CODE_ENHANCED_TELEMETRY_BETA",
    "OTEL_TRACES_EXPORTER",
    "OTEL_LOGS_EXPORTER",
    "OTEL_METRICS_EXPORTER",
    "OTEL_EXPORTER_OTLP_PROTOCOL",
    "OTEL_EXPORTER_OTLP_ENDPOINT",
    "OTEL_EXPORTER_OTLP_HEADERS",
    "OTEL_LOG_USER_PROMPTS",
    "OTEL_LOG_TOOL_DETAILS",
)
# Exports the whole conversation. Boundroom never sets it, whatever the capture level.
NEVER_SET = "OTEL_LOG_RAW_API_BODIES"


@dataclass(frozen=True)
class RunnerTelemetry:
    variables: dict[str, str]  # what Boundroom adds to the runner's environment
    passthrough: tuple[str, ...]  # runner telemetry variables the user had already exported
    note: str = ""

    def report(self) -> dict[str, Any]:
        """Names only, never values: the headers among them are secrets."""
        return {
            "runner_variables": sorted(self.variables),
            "runner_passthrough": list(self.passthrough),
            "runner_note": self.note,
        }


def runner_environment(settings: TelemetrySettings, environ: Any, session: Any, run_id: str, slice_id: str) -> RunnerTelemetry:
    """What the runner gets, for its spans to nest under ``boundroom.agent_session`` (RA-TEL-004).

    Nothing at all while Boundroom telemetry is off (UD-1). With it on, the trace context always;
    the runner's own exporter only when ``runner`` isn't off and the destination is the user's
    OTLP endpoint (UD-9).
    """
    if not settings.enabled or session is None:
        return RunnerTelemetry({}, ())
    context = session.get_span_context()
    variables = {"TRACEPARENT": f"00-{context.trace_id:032x}-{context.span_id:016x}-01"}
    if "OTEL_RESOURCE_ATTRIBUTES" not in environ:
        variables["OTEL_RESOURCE_ATTRIBUTES"] = f"boundroom.run_id={run_id},boundroom.slice_id={slice_id}"
    passthrough = tuple(name for name in (*RUNNER_DESTINATION_VARIABLES, NEVER_SET) if name in environ)
    if settings.runner == "off":
        return RunnerTelemetry(variables, passthrough)
    if passthrough:
        return RunnerTelemetry(variables, passthrough, "the user set the runner's telemetry; Boundroom left it as it is")
    if settings.mode != "otlp":
        return RunnerTelemetry(
            variables, passthrough, "runner telemetry needs an otlp destination; file mode traces the supervisor only"
        )
    variables |= {
        "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
        "CLAUDE_CODE_ENHANCED_TELEMETRY_BETA": "1",
        "OTEL_TRACES_EXPORTER": "otlp",
        "OTEL_LOGS_EXPORTER": "otlp",
        "OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf",
        "OTEL_EXPORTER_OTLP_ENDPOINT": str(settings.endpoint),
    }
    if settings.headers:
        variables["OTEL_EXPORTER_OTLP_HEADERS"] = ",".join(f"{name}={value}" for name, value in settings.headers.items())
    if settings.runner == "content":
        variables |= {"OTEL_LOG_USER_PROMPTS": "1", "OTEL_LOG_TOOL_DETAILS": "1"}
    return RunnerTelemetry(variables, passthrough)
