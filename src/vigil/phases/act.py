"""ACT: stage the review, and push a fix only when it is proven green.

ACT's contract is I1: it may not run unless VERIFY completed or was skipped. Every write it
performs goes through the dispatcher, so the policy engine sees it and the effects ledger records
it. ACT never merges and never approves -- there is no rule that would allow it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from vigil.errors import InvariantViolation
from vigil.phases.base import BasePhase

if TYPE_CHECKING:
    from vigil.runtime import RunContext


class ActPhase(BasePhase):
    phase = "ACT"

    async def run(self, ctx: "RunContext") -> object:
        if not (ctx.state.verify_done or ctx.state.verify_skipped):
            # The orchestrator guards this too (I1); this is the phase's own line of defence.
            # Raising is the honest failure: the orchestrator records it and the run goes fatal,
            # rather than ACT inventing a way to continue.
            raise InvariantViolation("I1", "ACT without VERIFY")
        state = ctx.state
        findings = list(state.findings)
        ctx.record(
            "review_staged",
            {"review_id": "", "comments": len(findings), "reason": "pending"},
        )
        return self.ok({"review": None, "reasons": []})
