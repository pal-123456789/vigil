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
        pr = await forge.get_pr(trig.repo, trig.pr)
        files = list(getattr(pr, "files", []) or [])
        if len(files) > MAX_FILES:
            return self.over_cap("files")
        additions = sum(int(getattr(f, "additions", 0) or 0) for f in files)
        deletions = sum(int(getattr(f, "deletions", 0) or 0) for f in files)
        if additions + deletions > MAX_CHANGED_LINES:
            return self.over_cap("changed_lines")
        ci = None
        if forge is not None:
            try:
                ci = await forge.get_ci_state(trig.repo, getattr(pr, "head_sha", ""))
            except Exception:  # noqa: BLE001 - CI is optional; its absence is a degradation
                ci = None
        ctx.record(
            "gather",
            {
                "files": len(files),
                "additions": additions,
                "deletions": deletions,
                "ci_state": getattr(ci, "state", "unknown") if ci is not None else "unknown",
                "truncated": [],
            },
        )
        patch = {"pr": pr, "gather": {"files": len(files), "additions": additions,
                                      "deletions": deletions}}
        return self.ok(patch)
