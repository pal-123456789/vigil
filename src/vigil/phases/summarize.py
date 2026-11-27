"""SUMMARIZE: post the one review, then stop.

Vigil submits exactly one review per head sha. If the head moved while the run was working, it
discards instead of posting against a stale revision.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from vigil.phases.base import BasePhase

if TYPE_CHECKING:
    from vigil.runtime import RunContext


class SummarizePhase(BasePhase):
    phase = "SUMMARIZE"

    async def run(self, ctx: "RunContext") -> object:
        forge = ctx.deps.forge
        trig = ctx.trigger
        state = ctx.state
        if forge is None or trig is None:
            return self.ok()

        # The head must still be the one we reviewed.
        head = getattr(state.pr, "head_sha", "") if state.pr is not None else ""
        live = head
        if hasattr(forge, "get_ref_head"):
            try:
                live = await forge.get_ref_head(trig.repo, getattr(state.pr, "ref", "main")) or head
            except Exception:  # noqa: BLE001 - a failed re-read must not block the review
                live = head
        if head and live and head != live:
            ctx.record(
                "review_discarded",
                {"review_id": "", "reason": "head_moved", "comments": len(state.findings)},
            )
            ctx.reasons("head_moved_before_submit")
            return self.ok({"review": None}, "head_moved")

        ctx.record(
            "review_submitted",
            {
                "review_id": getattr(state.review, "id", "") if state.review else "",
                "comments": len(state.findings),
            },
        )
        return self.ok()
