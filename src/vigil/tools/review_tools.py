"""The review tools: stage one, submit one (MOD-09).

Two tools rather than one, because the two steps fail differently and the trace should show which
one happened. A staged review that is never submitted is a real intermediate state -- it is what
makes compensation possible (discard the pending review and nothing was ever posted), and it is why
a kill between the two leaves a clean abort rather than a half-published opinion.

Both are WRITE_REMOTE, so the dispatcher records an idempotency key and the effects ledger makes a
resumed run reuse the same review instead of posting a second one.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from vigil.errors import PermanentError
from vigil.models import ToolSpec
from vigil.tools.schemas import (
    DiscardReviewArgs,
    DiscardReviewResult,
    StageReviewArgs,
    StageReviewResult,
    SubmitReviewArgs,
    SubmitReviewResult,
)

if TYPE_CHECKING:
    from vigil.runtime import ToolCtx
    from vigil.tools.registry import ToolRegistry

#: Both tools belong to ACT: nothing else may post to the forge.
WRITE_PHASES = frozenset({"ACT", "SUMMARIZE"})


async def stage_review(args: StageReviewArgs, ctx: "ToolCtx") -> StageReviewResult:
    """Create the pending review. One review, staged once."""
    forge = ctx.deps.forge
    if forge is None:
        raise PermanentError("forge", None, "no forge bound")
    draft = _draft(args, ctx)
    handle = await forge.create_pending_review(draft)
    # A forge may spell the id either way; accept both rather than depending on one. The state is
    # normalised to upper case for the same reason.
    review_id = str(getattr(handle, "review_id", "") or getattr(handle, "id", "") or "")
    state = str(getattr(handle, "state", "PENDING") or "PENDING").upper()
    # Write-ahead, before returning: if a kill lands now, the dispatcher discards this result, and
    # this note is the only way the abort path learns which review to withdraw.
    note = getattr(ctx, "on_effect", None)
    if callable(note) and review_id:
        note("stage_review", review_id=review_id, repo=ctx.repo, pr=ctx.pr)
    return StageReviewResult(review_id=review_id, comments=len(draft.comments), state=state)


async def submit_review(args: SubmitReviewArgs, ctx: "ToolCtx") -> SubmitReviewResult:
    """Submit the review that was staged. Never a second one."""
    forge = ctx.deps.forge
    if forge is None:
        raise PermanentError("forge", None, "no forge bound")
    if str(args.event).upper() != "COMMENT":
        # Second layer: R-REVIEW-EVENT already denies this before the handler can run.
        raise PermanentError("forge", None, f"Vigil only ever submits COMMENT reviews, not {args.event!r}")
    from vigil.models import ReviewHandle

    handle = ReviewHandle(review_id=args.review_id, state="PENDING", repo=ctx.repo, pr=ctx.pr)
    # Some forges read `.id`; the model names it `review_id`. Expose both rather than making every
    # forge depend on one spelling -- an `id` of None in the record is a cosmetic bug that looks
    # like a missing review.
    object.__setattr__(handle, "id", args.review_id)
    out = await forge.submit_review(handle, args.body, accept_heads=frozenset(args.accept_heads or []))
    return SubmitReviewResult(
        review_id=str(getattr(out, "review_id", "") or getattr(out, "id", "") or args.review_id),
        state=str(getattr(out, "state", "SUBMITTED") or "SUBMITTED").upper(),
        comments=args.comments,
    )


async def discard_review(args: DiscardReviewArgs, ctx: "ToolCtx") -> DiscardReviewResult:
    """Withdraw a PENDING review. The compensation write: what makes stage-then-submit reversible.

    It is a tool, dispatched like every other write, so the withdrawal is policy-checked (R-DISCARD
    allows only a code-originated discard of a review THIS run staged; R-DISCARD-OTHER denies the
    rest) and recorded as a tool call. Before 29 Nov the abort path called the forge directly, so the
    two rules existed and could never fire.
    """
    forge = ctx.deps.forge
    if forge is None:
        raise PermanentError("forge", None, "no forge bound")
    from vigil.models import ReviewHandle

    handle = ReviewHandle(review_id=args.review_id, state="PENDING", repo=ctx.repo, pr=ctx.pr)
    await forge.delete_pending_review(handle)
    return DiscardReviewResult(review_id=args.review_id, discarded=True)


def _draft(args: StageReviewArgs, ctx: "ToolCtx") -> Any:
    """Build the ReviewDraft the forge expects from the tool's arguments."""
    from vigil.models import ReviewComment, ReviewDraft

    comments = [
        ReviewComment(
            path=c.path,
            line=int(c.line),
            side=str(c.side or "RIGHT"),  # type: ignore[arg-type]
            start_line=None,
            body=c.body,
            finding_ids=list(c.finding_ids or []),
            start_side=None,
        )
        for c in args.comments
        if c.path and c.line
    ]
    return ReviewDraft(
        commit_id=args.commit_id,
        comments=comments,
        summary_md=args.summary_md,
        idem_key=ctx.idem_key or "",
        repo=ctx.repo,
        pr=ctx.pr,
        accept_heads=list(args.accept_heads or []),
    )


def register_review_tools(registry: "ToolRegistry") -> None:
    """Wire the review tools. Called after the read tools, before freeze()."""
    registry.register(
        ToolSpec(
            name="stage_review",
            capability="WRITE_REMOTE",
            blast="PR",
            reversible=True,
            idempotent=True,
            allowed_phases=WRITE_PHASES,
            input_model=StageReviewArgs,
            output_model=StageReviewResult,
            timeout_s=30.0,
            owner_module="MOD-09",
            effect="remote_marker",
        ),
        stage_review,
    )
    registry.register(
        ToolSpec(
            name="submit_review",
            capability="WRITE_REMOTE",
            blast="PR",
            reversible=True,
            idempotent=True,
            allowed_phases=WRITE_PHASES,
            input_model=SubmitReviewArgs,
            output_model=SubmitReviewResult,
            timeout_s=30.0,
            owner_module="MOD-09",
            effect="remote_ref",
        ),
        submit_review,
    )
    registry.register(
        ToolSpec(
            name="discard_review",
            capability="WRITE_REMOTE",
            blast="PR",
            reversible=False,
            idempotent=True,
            allowed_phases=WRITE_PHASES,
            input_model=DiscardReviewArgs,
            output_model=DiscardReviewResult,
            timeout_s=30.0,
            owner_module="MOD-09",
            effect="remote_ref",
        ),
        discard_review,
    )


__all__ = ["WRITE_PHASES", "discard_review", "register_review_tools", "stage_review", "submit_review"]
