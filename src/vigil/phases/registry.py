"""Assemble the phase map handed to the orchestrator."""

from __future__ import annotations

from typing import Any

from vigil.phases.act import ActPhase
from vigil.phases.analyze import AnalyzePhase
from vigil.phases.escalate import EscalatePhase
from vigil.phases.gather import GatherPhase
from vigil.phases.init import InitPhase
from vigil.phases.plan import PlanPhase
from vigil.phases.summarize import SummarizePhase
from vigil.phases.verify import VerifyPhase


def default_phases() -> dict[str, Any]:
    """The eight handlers, keyed by phase name."""
    handlers = (
        InitPhase(),
        PlanPhase(),
        GatherPhase(),
        AnalyzePhase(),
        VerifyPhase(),
        ActPhase(),
        SummarizePhase(),
        EscalatePhase(),
    )
    return {h.phase: h for h in handlers}


#: Alias kept for callers that prefer an explicit name.
build_phases = default_phases

__all__ = ["build_phases", "default_phases"]
