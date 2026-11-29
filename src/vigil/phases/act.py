"""ACT: compose the review and stage it (MOD-09).

ACT's contract is I1: it may not run unless VERIFY completed or was skipped. Beyond that it does
exactly two things:

1. compose one review from the findings, anchoring each comment to a line the diff can address;
2. stage it as a PENDING review through the DISPATCHER, so the policy engine sees the write and the
   effects ledger records it.

Staging rather than submitting is deliberate. A pending review is invisible until it is submitted,
which is what makes compensation possible: if the head moves or a kill arrives between the two
steps, discarding the pending review leaves nothing behind. A design that posted the review here
could not un-post it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from vigil.errors import InvariantViolation
from vigil.phases.base import BasePhase

if TYPE_CHECKING:
    from vigil.runtime import RunContext


class ActPhase(BasePhase):
    """Compose and stage exactly one review."""

    phase = "ACT"

    async def run(self, ctx: "RunContext") -> object:
        if not (ctx.state.verify_done or ctx.state.verify_skipped):
            # The orchestrator guards this too (I1); this is the phase's own line of defence.
            raise InvariantViolation("I1", "ACT without VERIFY")

        state = ctx.state
        pr = state.pr
        if pr is None:
            return self.escalate("nothing_to_review")

        # ---- 1. compose ------------------------------------------------------
        from vigil.review.compose import build_review, run_marker
        from vigil.verify.grounding import changed_lines_for, line_texts_for, verify_findings

        index = self._index(ctx)
        review_cfg = ctx.repo_config().get("review") or {}
        # The last gate before posting: nothing ungrounded reaches a human's pull request.
        report = verify_findings(
            list(state.findings), index, changed_lines=changed_lines_for(pr), line_texts=line_texts_for(pr)
        )
        # NO plan event here. The plan is created once by PLAN and is the only source of a
        # tool's legitimacy (R-PLAN row 8); a phase that emitted its own step would be inventing
        # authority. `build_steps` already maps the `act` objective to `stage_review` under step
        # S6, and the call below names that step.
        draft, unanchored = build_review(
            report.kept,
            index,
            pr,
            run_id=ctx.run_id,
            idem_key=getattr(getattr(ctx, "trigger", None), "repo", ""),
            verified=bool(state.verify_done),
            degraded=list(state.degraded_caps),
            budget_usd=float(getattr(ctx.budget, "cost_usd", 0.0)),
            marker=run_marker(ctx.run_id),
            # The same number the policy engine checks the staged review against (R-REVIEW-SIZE),
            # so composing within it can never be denied for size.
            max_comments=ctx.comment_cap(),
            # `[review]` in .vigil.toml (or its defaults): noise limits on INLINE comments only; a
            # finding kept out of the inline set still appears in the summary.
            max_comments_per_file=_opt_int(review_cfg.get("max_comments_per_file")),
            min_severity_inline=str(review_cfg.get("min_severity_inline") or "") or None,
        )
        if unanchored:
            ctx.reasons(f"unanchored:{len(unanchored)}")

        # ---- 2. stage it, through the dispatcher -----------------------------
        # Build the tool arguments EXPLICITLY rather than dumping the message model. A
        # `ReviewComment` carries `start_line`/`start_side` (None for a single-line comment), and the
        # tool's argument model forbids extras, so a wholesale dump is rejected by R-SCHEMA before
        # the policy engine ever sees it. That strictness is correct -- it is what keeps a tool's
        # declared shape honest -- so the caller is what has to be precise.
        comments = [
            {
                "path": c.path,
                "line": int(c.line),
                "side": str(c.side or "RIGHT"),
                "body": c.body,
                "finding_ids": list(c.finding_ids or []),
            }
            for c in draft.comments
            if c.path and c.line
        ]
        call = ctx.new_call(
            "stage_review",
            {
                "commit_id": draft.commit_id,
                "comments": comments,
                "summary_md": draft.summary_md,
                "accept_heads": list(draft.accept_heads or []),
            },
            rationale="stage the review for this run",
            plan_step="S6",
        )
        out = await ctx.dispatch(call)
        if out.status == "needs_approval":
            # A write the policy wants a human to approve. The review is NOT posted; the run says so.
            ctx.record(
                "approval_required",
                {"call_id": call.call_id, "token_id": out.rule_id or "", "expires": ""},
            )
            return self.ok({"reasons": ["approval_required"]})
        # `skipped` with a payload is the effects ledger saying the previous attempt of a RESUMED run already
        # staged this exact review (or the forge confirmed it on reconcile): the same review, not a failure.
        if not (out.status == "ok" or (out.status == "skipped" and out.payload)):
            # A refused or failed write is not a crash. The run finishes and explains.
            ctx.reasons(f"stage_review:{out.status}")
            return self.ok({"review": None})

        payload = out.payload or {}
        from vigil.models import ReviewHandle

        handle = ReviewHandle(
            review_id=str(payload.get("review_id") or ""),
            state="PENDING",
            repo=pr.repo,
            pr=pr.number,
        )
        ctx.record(
            "review_staged",
            {
                "review_id": handle.review_id,
                "comments": int(payload.get("comments") or len(draft.comments)),
                "reason": "pending",
            },
        )
        return self.ok({"review": handle})

    @staticmethod
    def _index(ctx: "RunContext") -> object:
        from vigil.forge.diff import build_commentable

        pr = ctx.state.pr
        return build_commentable(list(getattr(pr, "files", []) or [])) if pr is not None else None


def _opt_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


__all__ = ["ActPhase"]
