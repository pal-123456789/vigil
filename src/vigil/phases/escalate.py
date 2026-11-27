"""ESCALATE: stop and say precisely what a human needs to decide.

Nothing is posted here except the question. The run is not a failure: ``derive_status`` turns an
escalation into ``needs_human``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from vigil.phases.base import BasePhase

if TYPE_CHECKING:
    from vigil.runtime import RunContext


class EscalatePhase(BasePhase):
    phase = "ESCALATE"

    async def run(self, ctx: "RunContext") -> object:
        reason = ctx.state.escalation or "unspecified"
        ctx.record("question_posted", {"text": f"Needs a human: {reason}", "reason": reason})
        return self.ok()

    def escalate(self, reason: str, patch: dict | None = None):  # pragma: no cover
        return super().escalate(reason, patch)
