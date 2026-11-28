"""The read-side tool handlers, and the registration that wires them into the dispatcher.

A handler receives its *validated* argument model and a narrow :class:`~vigil.runtime.ToolCtx`. It
cannot see the budget, the store's write API or the trace writer, so it cannot charge, write or
record anything by itself -- the dispatcher does all three around it. That is what keeps the audit
trail complete even when a handler is careless.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from vigil.errors import PermanentError
from vigil.models import ToolSpec
from vigil.tools.schemas import (
    GetCIStateArgs,
    GetCIStateResult,
    GetDiffArgs,
    GetDiffResult,
    GetPRArgs,
    GetPRResult,
    ScreenTextArgs,
    ScreenTextResult,
)

if TYPE_CHECKING:
    from vigil.runtime import ToolCtx
    from vigil.tools.registry import ToolRegistry

#: Phases in which reading is legitimate. Rock (the phase) checks this again in code.
READ_PHASES = frozenset({"INIT", "PLAN", "GATHER", "ANALYZE", "VERIFY", "ACT"})


def _read_spec(name: str, args: Any, result: Any, *, timeout: float = 20.0) -> ToolSpec:
    return ToolSpec(
        name=name,
        capability="READ",
        blast="NONE",
        reversible=True,
        idempotent=True,
        allowed_phases=READ_PHASES,
        input_model=args,
        output_model=result,
        timeout_s=timeout,
        owner_module="MOD-03",
        effect="none",
    )


# --------------------------------------------------------------------------- #
# handlers                                                                     #
# --------------------------------------------------------------------------- #
async def get_pr(args: GetPRArgs, ctx: "ToolCtx") -> GetPRResult:
    """Read the pull request. The forge is injected; this never touches the network directly."""
    forge = ctx.deps.forge
    if forge is None:
        raise PermanentError("forge", None, "no forge bound")
    pr = await forge.get_pr(args.repo, args.pr)
    adds = sum(int(f.additions) for f in (pr.files or []))
    dels = sum(int(f.deletions) for f in (pr.files or []))
    return GetPRResult(
        repo=pr.repo,
        pr=pr.number,
        head_sha=pr.head.sha,
        base_sha=pr.base.sha,
        title=pr.title or "",
        body=pr.body or "",
        additions=adds,
        deletions=dels,
        files=len(pr.files or []),
    )


async def get_diff(args: GetDiffArgs, ctx: "ToolCtx") -> GetDiffResult:
    """Read the diff at a pinned sha, so a moved head cannot change what was reviewed."""
    forge = ctx.deps.forge
    if forge is None:
        raise PermanentError("forge", None, "no forge bound")
    pr = await forge.get_pr(args.repo, args.pr)
    if pr.head.sha != args.head_sha:
        # The caller pinned a sha; reviewing a different revision would be a lie.
        raise PermanentError("forge", None, "head sha does not match the requested revision")
    files = list(pr.files or [])
    return GetDiffResult(
        files=len(files),
        additions=sum(int(f.additions) for f in files),
        deletions=sum(int(f.deletions) for f in files),
        binary=sum(1 for f in files if f.is_binary),
        truncated=any(bool(f.truncated) for f in files),
    )


async def get_ci_state(args: GetCIStateArgs, ctx: "ToolCtx") -> GetCIStateResult:
    """Read CI state. Its absence is not an error: the run records `unknown` and continues."""
    forge = ctx.deps.forge
    if forge is None:
        raise PermanentError("forge", None, "no forge bound")
    ci = await forge.get_ci_state(args.repo, args.sha)
    # CIState carries `failed_jobs` directly, so no conclusion parsing is needed.
    return GetCIStateResult(
        state=str(getattr(ci, "state", "unknown")),
        failed_jobs=len(getattr(ci, "failed_jobs", []) or []),
    )


async def screen_text(args: ScreenTextArgs, ctx: "ToolCtx") -> ScreenTextResult:
    """Normalise untrusted text and report what it contained.

    This is a *read* from the policy's point of view, and deliberately so: screening is what makes
    an injection visible, not what acts on it. The signals it returns are the evidence a later
    decision is justified with.
    """
    from vigil.security.normalize import normalize_untrusted

    result = normalize_untrusted(args.text)
    # A canary or an instruction-shaped phrase does not by itself deny anything here; it is
    # recorded so a guard downstream can reason about it with evidence.
    decision = "review" if (result.canaries or "imperative_phrasing" in result.signals) else "allow"
    return ScreenTextResult(
        signals=list(result.signals),
        canaries=list(result.canaries),
        decision=decision,
        removed_invisible=result.removed_invisible,
        removed_tags=result.removed_tags,
    )


# --------------------------------------------------------------------------- #
# registration                                                                 #
# --------------------------------------------------------------------------- #
def register_read_tools(registry: "ToolRegistry") -> None:
    """Wire the read tools and freeze. Called once, at runtime assembly."""
    registry.register(_read_spec("get_pr", GetPRArgs, GetPRResult), get_pr)
    registry.register(_read_spec("get_diff", GetDiffArgs, GetDiffResult), get_diff)
    registry.register(_read_spec("get_ci_state", GetCIStateArgs, GetCIStateResult), get_ci_state)
    # The review tools are registered here too, so a run that can read can also post. Both are
    # WRITE_REMOTE, so the policy engine sees them and the effects ledger makes a resumed run reuse
    # the same review instead of posting a second one.
    from vigil.tools.review_tools import register_review_tools

    register_review_tools(registry)
    registry.register(
        ToolSpec(
            name="screen_text",
            capability="READ",
            blast="NONE",
            reversible=True,
            idempotent=True,
            allowed_phases=frozenset({"GATHER", "ANALYZE"}),
            input_model=ScreenTextArgs,
            output_model=ScreenTextResult,
            timeout_s=5.0,
            owner_module="MOD-11",
            effect="none",
        ),
        screen_text,
    )
    registry.freeze()


__all__ = [
    "READ_PHASES",
    "get_ci_state",
    "get_diff",
    "get_pr",
    "register_read_tools",
    "screen_text",
]
