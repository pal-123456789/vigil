"""Idempotency keys and argument digests (MOD-00 §1, MOD-01 §5.3).

A write to a remote system is performed at most once per key. The key is derived only from stable
inputs -- never from a timestamp or a call id -- so a resumed run recomputes the same key and the
effects ledger can tell it the write already happened.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from vigil.util.canon import canon, sha256_hex

if TYPE_CHECKING:
    from vigil.models import ProposedCall, ToolSpec
    from vigil.runtime import RunContext

#: Capabilities that change something outside this process.
WRITE_CAPABILITIES = frozenset({"WRITE_REMOTE", "WRITE_LOCAL"})


def should_be_idempotent(spec: "ToolSpec", call: "ProposedCall") -> bool:
    """True when the call must be recorded in the effects ledger before it runs.

    Every write, compensations included. This used to exempt ``call.compensation`` -- a field
    ``ProposedCall`` does not have, so the exemption never applied. Recording a compensation is the
    right behaviour anyway: a withdrawn review is an effect, and the ledger is what proves it happened
    exactly once (the dispatcher passes the compensation flag separately, for budget and phase).
    """
    return spec.capability in WRITE_CAPABILITIES


def args_digest(args: Any) -> str:
    """SHA-256 over the canonical form of the arguments (redacted upstream)."""
    return sha256_hex(canon(args))


def idem_key(ctx: "RunContext", spec: "ToolSpec", args: Any) -> str:
    """``sha256(repo|pr|tool|args)`` -- stable across resume, blind to volatile fields."""
    trig = getattr(ctx, "trigger", None)
    repo = getattr(trig, "repo", "") or ""
    pr = getattr(trig, "pr", 0) or 0
    basis = f"{repo}|{pr}|{spec.name}|{args_digest(args)}"
    return sha256_hex(basis)


def marker_for(idem: str) -> str:
    """The HTML comment that lets a resumed run reconcile an in-doubt write."""
    return f"<!-- vigil:f={idem} -->"


def sentinel(idem: str) -> str:
    """A short human-visible tag used in commit messages and review bodies."""
    return f"vigil:{idem[:12]}"


__all__ = ["WRITE_CAPABILITIES", "args_digest", "idem_key", "marker_for", "sentinel", "should_be_idempotent"]
