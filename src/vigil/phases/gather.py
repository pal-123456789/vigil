"""GATHER: fetch the pull request, the diff and the CI state.

Caps are enforced *here*, before analysis, because a diff that is too large cannot be reviewed
honestly and must escalate rather than be silently truncated.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from vigil.phases.base import BasePhase

if TYPE_CHECKING:
    from vigil.runtime import RunContext

#: The built-in CEILINGS. Beyond the effective caps (``RunContext.size_caps``: these, the operator's
#: settings and ``[triggers]``, lowest wins) the run escalates instead of pretending to review.
MAX_FILES = 100
MAX_CHANGED_LINES = 2000


def path_ignored(path: str, globs: list[str]) -> bool:
    """Whether a changed file matches an ``[paths] ignore`` glob.

    ``**/`` also matches at the repository root (``**/vendor/**`` covers ``vendor/x.py``), because
    that is what a reader of the glob expects and what ``fnmatch`` alone would not do.
    """
    from fnmatch import fnmatchcase

    clean = path.lstrip("/")
    for glob in globs:
        if fnmatchcase(clean, glob):
            return True
        if glob.startswith("**/") and fnmatchcase(clean, glob[3:]):
            return True
    return False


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
        # `[paths] ignore` (vendored code, minified bundles, lockfiles by default): skipped BEFORE the
        # size caps and the analysis, and named in the trace, so "not reviewed" is never silent.
        globs = ctx.ignored_paths()
        ignored = [str(f.path) for f in files if path_ignored(str(getattr(f, "path", "")), globs)]
        if ignored:
            files = [f for f in files if str(f.path) not in set(ignored)]
            pr = pr.model_copy(update={"files": files})
        # The caps are the LOWEST of the built-in ceiling, the operator's setting and `[triggers]`.
        # They were two constants, so neither the setting nor the file could lower them.
        max_files, max_lines = ctx.size_caps()
        if len(files) > max_files:
            return self.over_cap("files")
        additions = sum(int(getattr(f, "additions", 0) or 0) for f in files)
        deletions = sum(int(getattr(f, "deletions", 0) or 0) for f in files)
        if additions + deletions > max_lines:
            return self.over_cap("changed_lines")
        ci_state = "unknown"
        # The snapshot goes into the state BEFORE the CI read. R-TARGET allows a sha-bearing call only
        # for this run's own shas, which it reads from state.pr; with the snapshot still local, the
        # head was unknown and EVERY run's CI read was denied ("target outside this run"), so ci_state
        # was always "unknown" -- in the shipped evidence too (found 29 Nov via a live GitHub run).
        ctx.state = ctx.state.model_copy(update={"pr": pr})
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
                "ignored": ignored[:50],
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
