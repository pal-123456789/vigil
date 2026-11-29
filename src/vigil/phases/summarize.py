"""SUMMARIZE: submit the staged review, then stop (MOD-09).

The head is re-read first. If it moved while the run was working, the review would be attached to a
revision nobody asked about, so the pending review is DISCARDED and the run says why. A stale
review is worse than no review: it is an opinion about code that is no longer there.

Vigil submits exactly one review per head sha, and it never merges.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from vigil.phases.base import BasePhase

if TYPE_CHECKING:
    from vigil.runtime import RunContext


class SummarizePhase(BasePhase):
    """Submit the one review, or discard it if the revision moved."""

    phase = "SUMMARIZE"

    async def run(self, ctx: "RunContext") -> object:
        state = ctx.state
        handle = state.review
        pr = state.pr
        if handle is None or not getattr(handle, "review_id", ""):
            # Nothing was staged: a read-only or degraded run. Say so rather than pretending.
            ctx.record("review_discarded", {"review_id": "", "reason": "nothing_staged", "comments": 0})
            return self.ok()

        # ---- has the revision moved under us? --------------------------------
        moved = await self._head_moved(ctx)
        if moved:
            ctx.record(
                "review_discarded",
                {
                    "review_id": handle.review_id,
                    "reason": "head_moved",
                    "comments": len(state.findings),
                },
            )
            ctx.reasons("head_moved_before_submit")
            await self._discard(ctx, handle)
            return self.ok({"review": None}, "head_moved")

        # ---- submit, through the dispatcher ----------------------------------
        body = self._body(ctx)
        call = ctx.new_call(
            "submit_review",
            {
                "review_id": str(handle.review_id),
                "body": body,
                "comments": len(state.findings),
                "accept_heads": [pr.head.sha] if pr is not None else [],
                "event": "COMMENT",
            },
            rationale="submit the staged review for this head revision",
            plan_step="S7",
        )
        out = await ctx.dispatch(call)
        # `skipped`: a resumed run's previous attempt already submitted this review (effects ledger).
        if out.status not in ("ok", "skipped"):
            ctx.reasons(f"submit_review:{out.status}")
            return self.ok({"review": None})
        ctx.record(
            "review_submitted",
            {"review_id": str(handle.review_id), "comments": len(state.findings)},
        )
        # Reflect it in the state as well. Leaving the handle at PENDING made the run summary report
        # "review rev_1 (PENDING)" for a review that HAD been submitted -- a summary that
        # understates what happened is a summary a reader learns not to trust.
        submitted = handle.model_copy(update={"state": "SUBMITTED"})
        return self.ok({"review": submitted})

    # -- helpers ---------------------------------------------------------------
    async def _head_moved(self, ctx: "RunContext") -> bool:
        """True when the remote head is no longer the one this run reviewed."""
        forge = getattr(ctx.deps, "forge", None)
        pr = ctx.state.pr
        if forge is None or pr is None:
            return False
        reader = getattr(forge, "get_ref_head", None)
        if not callable(reader):
            return False
        try:
            live = await reader(pr.repo, pr.head.ref)
        except Exception:  # noqa: BLE001 - a failed re-read must not block the review
            return False
        return bool(live and str(live) != pr.head.sha)

    async def _discard(self, ctx: "RunContext", handle: object) -> None:
        """Withdraw the stale pending review through the ``discard_review`` tool. Never raises.

        Through the dispatcher, like every other write, so R-DISCARD decides it (this run's own review
        only) and the trace records it as a tool call. It used to call the forge directly.
        """
        rid = str(getattr(handle, "review_id", ""))
        error = ""
        try:
            call = ctx.new_call(
                "discard_review",
                {"review_id": rid, "reason": "head_moved"},
                rationale="the head moved: a review of the old revision must not be submitted",
            )
            out = await ctx.dispatch(call)
            if out.status != "ok":
                error = str(out.reason or out.rule_id or out.status)
        except Exception as exc:  # noqa: BLE001 - compensation is best effort
            error = type(exc).__name__
        data: dict[str, object] = {"route": "discard_review", "target": rid, "ok": not error}
        if error:
            data["error"] = error
            ctx.reasons("review_left_pending")
        ctx.record("compensation_write", data)

    @staticmethod
    def _body(ctx: "RunContext") -> str:
        """The review body, rebuilt from the findings so it always matches what was kept."""
        from vigil.review.compose import run_marker, summary_markdown

        state = ctx.state
        return summary_markdown(
            list(state.findings),
            run_id=ctx.run_id,
            verified=bool(state.verify_done),
            degraded=list(state.degraded_caps),
            budget_usd=float(getattr(ctx.budget, "cost_usd", 0.0)),
            marker=run_marker(ctx.run_id),
        )


__all__ = ["SummarizePhase"]
