"""GATHER: fetch the pull request, the diff and the CI state.

Caps are enforced *here*, before analysis, because a diff that is too large cannot be reviewed
honestly and must escalate rather than be silently truncated.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from vigil.phases.base import BasePhase

if TYPE_CHECKING:
    from vigil.runtime import RunContext

#: Beyond these the run escalates instead of pretending to review.
MAX_FILES = 100
MAX_CHANGED_LINES = 2000


class GatherPhase(BasePhase):
    phase = "GATHER"

    async def run(self, ctx: "RunContext") -> object:
        forge = ctx.deps.forge
        trig = ctx.trigger
        if forge is None or trig is None:
            return self.escalate("no_forge")
        # Read through the dispatcher, not the forge directly: every tool call must appear in the
        # trace with its policy decision, or the audit trail has a hole exactly where the agent
        # touched the outside world.
        read_pr = ctx.new_call(
            "get_pr",
            {"repo": trig.repo, "pr": trig.pr},
            rationale="read the pull request to review",
            plan_step="S1",
        )
        out = await ctx.dispatch(read_pr)
        if out.status != "ok":
            return self.escalate(f"get_pr_{out.status}", {"reasons": [f"get_pr:{out.status}"]})
        # The dispatcher has already recorded this call and its decision. The snapshot is re-read
        # from the bound forge because the tool's *result* is a summary by design: the full object
        # is needed locally and is not something to smuggle through the trace.
        pr = await forge.get_pr(trig.repo, trig.pr)
        files = list(getattr(pr, "files", []) or [])
        if len(files) > MAX_FILES:
            return self.over_cap("files")
        additions = sum(int(getattr(f, "additions", 0) or 0) for f in files)
        deletions = sum(int(getattr(f, "deletions", 0) or 0) for f in files)
        if additions + deletions > MAX_CHANGED_LINES:
            return self.over_cap("changed_lines")
        ci_state = "unknown"
        read_ci = ctx.new_call(
            "get_ci_state",
            {"repo": trig.repo, "sha": pr.head.sha},
            rationale="read CI state for the head revision",
            plan_step="S2",
        )
        ci_out = await ctx.dispatch(read_ci)
        if ci_out.status == "ok" and ci_out.payload:
            ci_state = str(ci_out.payload.get("state", "unknown"))
        ctx.record(
            "gather",
            {
                "files": len(files),
                "additions": additions,
                "deletions": deletions,
                "ci_state": ci_state,
                "truncated": [],
            },
        )
        patch = {
            "pr": pr,
            "gather": {
                "files": len(files),
                "additions": additions,
                "deletions": deletions,
                "ci_state": ci_state,
            },
        }
        return self.ok(patch)
