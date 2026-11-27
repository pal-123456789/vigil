"""ANALYZE: deterministic analyzers, then grounded model findings.

The order matters. Deterministic analyzers run first and are never skipped, so a model outage
degrades the run to "deterministic findings only" instead of producing nothing. That is the
``degraded`` transition (row 10), not a failure.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from vigil.phases.base import BasePhase

if TYPE_CHECKING:
    from vigil.runtime import RunContext


class AnalyzePhase(BasePhase):
    phase = "ANALYZE"

    async def run(self, ctx: "RunContext") -> object:
        state = ctx.state
        findings = list(state.findings)
        stats: dict[str, object] = {}
        degraded: list[str] = []

        analyzers = getattr(ctx.deps, "analyzers", None) or []
        for analyzer in analyzers:
            name = getattr(analyzer, "name", analyzer.__class__.__name__)
            try:
                produced = await analyzer.run(state.pr, ctx) if state.pr is not None else []
            except Exception as exc:  # noqa: BLE001 - one analyzer must not fail the phase
                stats[name] = {"status": "error", "error": type(exc).__name__}
                ctx.record(
                    "analyzer_run",
                    {"name": name, "findings": 0, "duration_ms": 0, "status": "error"},
                )
                continue
            produced = list(produced or [])
            findings.extend(produced)
            stats[name] = {"status": "ok", "findings": len(produced)}
            ctx.record(
                "analyzer_run",
                {"name": name, "findings": len(produced), "duration_ms": 0, "status": "ok"},
            )

        for finding in findings:
            ctx.record("finding", finding.model_dump(mode="json"))

        llm = getattr(ctx.deps, "llm", None)
        if llm is None:
            degraded.append("llm")
            ctx.record("degraded", {"capability": "llm", "why": "no provider bound"})
            ctx.degraded("llm")

        patch = {
            "findings": findings,
            "analyzer_stats": stats,
            "size_label": self._size_label(ctx),
        }
        if degraded:
            return self.degraded("llm", patch)
        return self.ok(patch)

    @staticmethod
    def _size_label(ctx: "RunContext") -> str:
        n = len(list(ctx.state.findings))
        if n <= 2:
            return "size/S"
        if n <= 6:
            return "size/M"
        if n <= 12:
            return "size/L"
        return "size/XL"
