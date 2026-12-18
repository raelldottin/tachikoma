from __future__ import annotations

from typing import Any, Optional

try:
    from sdk.combat.ports.report_sink import ReportSink as _PortReportSink
except Exception:
    _PortReportSink = None


_BaseClass = _PortReportSink if _PortReportSink is not None else object


class ReportRenderer(_BaseClass):
    def __init__(self, sink=None):
        self._sink = sink

    def render(self, report, *args, **kwargs):
        if hasattr(report, "render") and callable(getattr(report, "render")):
            try:
                return str(report.render())
            except Exception:
                pass
        return self._render_text(report)

    def _render_text(self, report):
        lines = []
        ge = getattr(report, "engine_version", getattr(report, "ENGINE_VERSION", ""))
        ds = getattr(report, "data_snapshot_id", getattr(report, "DATA_SNAPSHOT_ID", ""))
        gv = getattr(report, "game_version", getattr(report, "GAME_VERSION", ""))
        sv = getattr(report, "schema_version", getattr(report, "SCHEMA_VERSION", ""))
        met = getattr(report, "minimum_evidence_tier", None)
        mt = met.value if hasattr(met, "value") else met
        lines.append("# Combat Report")
        lines.append("")
        lines.append("- ENGINE_VERSION: %s" % ge)
        lines.append("- DATA_SNAPSHOT_ID: %s" % ds)
        lines.append("- GAME_VERSION: %s" % gv)
        lines.append("- SCHEMA_VERSION: %s" % sv)
        lines.append("- minimum_evidence_tier: %s" % mt)
        lines.append("")
        lines.append("## Metrics")
        for m in getattr(report, "metrics", []) or []:
            if hasattr(m, "name"):
                name = getattr(m, "name", "")
                value = getattr(m, "value", None)
                unit = getattr(m, "unit", "unitless")
                tier = getattr(m, "tier", None)
                tier_s = tier.value if hasattr(tier, "value") else tier
                heur = " (heuristic)" if getattr(m, "heuristic", False) else ""
                lines.append("- %s: %s %s [%s]%s" % (name, value, unit, tier_s, heur))
            elif isinstance(m, dict):
                lines.append("- %s: %s %s [%s]" % (
                    m.get("name"), m.get("value"), m.get("unit"), m.get("tier")))
            else:
                lines.append("- %s" % m)
        lines.append("")
        lines.append("## Unknowns")
        for u in getattr(report, "unknowns", []) or []:
            lines.append("- %s" % u)
        lines.append("")
        lines.append("## Assumptions")
        for a in getattr(report, "assumptions", []) or []:
            lines.append("- %s" % a)
        lines.append("")
        lines.append("## Reasons")
        for r in getattr(report, "reasons", []) or []:
            lines.append("- %s" % r)
        lines.append("")
        lines.append("## Heuristic labels")
        for h in getattr(report, "heuristic_labels", []) or []:
            lines.append("- %s" % h)
        return "\n".join(lines)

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

    def render_markdown(self, report, *args, **kwargs):
        return self.render(report)

    def render_text(self, report, *args, **kwargs):
        return self.render(report)

    def sink(self, report):
        out = self.render(report)
        if self._sink is not None and callable(self._sink):
            try:
                self._sink(report)
            except Exception:
                pass
        return out

    def emit(self, report):
        return self.sink(report)

    def write(self, report):
        return self.sink(report)

    def __call__(self, report):
        return self.render(report)

    @staticmethod
    def from_report(report):
        return ReportRenderer()


CombatReportRenderer = ReportRenderer
Renderer = ReportRenderer

# Concrete sink alias used by tests and callers. The port protocol (if
# available) is exposed separately so adapters can implement the interface
# without losing a constructible renderer.
ReportSinkPort = _PortReportSink if _PortReportSink is not None else ReportRenderer
ReportSink = ReportRenderer
