"""MOD-01 §5.2 orchestrator tests: the drive loop and its invariants."""

from __future__ import annotations

import asyncio
from typing import Any

from vigil.budget import Budget
from vigil.cancel import CancelToken
from vigil.errors import BudgetExhausted, HeadMoved, Unsafe
from vigil.models import BudgetLimits, Trigger
from vigil.orchestrator import Orchestrator, Outcome, build_context


class _Clock:
    fixed = True
    zero_timing = True
    zeroed_fields: frozenset[str] = frozenset()

    def __init__(self) -> None:
        self.k = 0

    def now_iso(self) -> str:
        self.k += 1
        return f"1970-01-01T00:00:00.{self.k:03d}Z"

    def mono_ns(self) -> int:
        return (self.k - 1) * 1_000_000

    def normalize_timing(self, data: dict[str, Any]) -> dict[str, Any]:
        return dict(data)


class _Trace:
    """A minimal sink recording (kind, phase, data) plus a seal."""

    head_hash = "0" * 64

    def __init__(self) -> None:
        self.ev: list[tuple[str, str, dict[str, Any]]] = []
        self.sealed = False

    def record(self, kind: str, phase: str, data: dict[str, Any], *, sync: bool = False) -> Any:
        self.ev.append((kind, phase, dict(data)))
        return (kind, phase, data)

    def seal(self, status: str | None = None, **kw: Any) -> dict[str, Any]:
        self.sealed = True
        return {
            "head_hash": self.head_hash,
            "n_events": len(self.ev),
            "sig": "",
            "pubkey_fp": "",
            "status": status,
            "key_kind": "none",
        }

    def kinds(self) -> list[str]:
        return [k for k, _, _ in self.ev]

    def phases(self, kind: str) -> list[str]:
        return [p for k, p, _ in self.ev if k == kind]


class _Phase:
    def __init__(self, phase: str, event: str = "ok", patch: dict[str, Any] | None = None) -> None:
        self.phase = phase
        self._event = event
        self._patch = patch

    async def run(self, ctx: Any) -> Outcome:
        return Outcome(self._event, "", self._patch)


class _Verify:
    """VERIFY's real side effect: it is the phase that sets verify_done."""

    phase = "VERIFY"

    async def run(self, ctx: Any) -> Outcome:
        return Outcome("ok", "", {"verify_done": True})


def _ctx(run_id: str = "r_1", **kw: Any) -> Any:
    return build_context(
        run_id=run_id,
        trigger=Trigger(kind="cli", repo="fake:fx03", pr=3, head_sha="a" * 40, mode="offline"),
        settings=None,
        clock=_Clock(),
        cancel=CancelToken(),
        budget=Budget.from_limits(BudgetLimits()),
        trace=_Trace(),
        **kw,
    )


def _phases() -> dict[str, Any]:
    phases: dict[str, Any] = {
        p: _Phase(p) for p in ("INIT", "PLAN", "GATHER", "ANALYZE", "ACT", "SUMMARIZE", "ESCALATE")
    }
    phases["VERIFY"] = _Verify()
    return phases


def test_happy_path_reaches_done_with_a_sealed_trace() -> None:
    ctx = _ctx()
    summary = asyncio.run(Orchestrator(ctx=ctx, phases=_phases()).drive())
    assert ctx.state.visited == ["INIT", "PLAN", "GATHER", "ANALYZE", "VERIFY", "ACT", "SUMMARIZE", "DONE"]
    assert ctx.state.phase == "DONE"
    assert summary["status"] == "done"
    assert ctx.trace.sealed


def test_exactly_one_run_start_and_one_run_end() -> None:
    """I3."""
    ctx = _ctx()
    asyncio.run(Orchestrator(ctx=ctx, phases=_phases()).drive())
    kinds = ctx.trace.kinds()
    assert kinds.count("run_start") == 1
    assert kinds.count("run_end") == 1


def test_every_phase_enter_is_paired_with_a_phase_exit() -> None:
    """I6."""
    ctx = _ctx()
    asyncio.run(Orchestrator(ctx=ctx, phases=_phases()).drive())
    assert ctx.trace.phases("phase_enter") == ctx.trace.phases("phase_exit")
    assert ctx.trace.phases("phase_enter") == [
        "INIT",
        "PLAN",
        "GATHER",
        "ANALYZE",
        "VERIFY",
        "ACT",
        "SUMMARIZE",
    ]


def test_act_is_refused_when_verify_sets_nothing() -> None:
    """I1.

    The guard reads state that the phase is allowed to change in its own patch, so it must be
    evaluated against the post-patch state. A VERIFY that forgets verify_done must not reach ACT.
    """
    phases = _phases()
    phases["VERIFY"] = _Phase("VERIFY")
    ctx = _ctx("r_i1")
    summary = asyncio.run(Orchestrator(ctx=ctx, phases=phases).drive())
    assert "ACT" not in ctx.state.visited
    assert summary["status"] == "failed"


def test_verify_skipped_also_reaches_act() -> None:
    phases = _phases()
    phases["VERIFY"] = _Phase("VERIFY", "degraded", {"verify_skipped": True})
    ctx = _ctx("r_skip")
    summary = asyncio.run(Orchestrator(ctx=ctx, phases=phases).drive())
    assert "ACT" in ctx.state.visited
    assert summary["status"] == "done"


def test_budget_exhaustion_is_a_soft_stop_that_still_explains_itself() -> None:
    class Boom:
        phase = "PLAN"

        async def run(self, ctx: Any) -> Outcome:
            raise BudgetExhausted("cost_usd")

    phases = _phases()
    phases["PLAN"] = Boom()
    ctx = _ctx("r_budget")
    summary = asyncio.run(Orchestrator(ctx=ctx, phases=phases).drive())
    assert ctx.state.visited == ["INIT", "PLAN", "ESCALATE", "DONE"]
    # A budget stop that escalates needs a human, and derive_status checks escalation before
    # partial, so the status is needs_human rather than degraded. Reporting "degraded" here would
    # hide the fact that nothing was reviewed and somebody has to look.
    assert summary["status"] == "needs_human"
    assert ctx.state.escalation
    assert ctx.state.partial is True
    assert "budget:cost_usd" in ctx.state.reasons


def test_unsafe_in_act_escalates_to_needs_human() -> None:
    class Boom:
        phase = "ACT"

        async def run(self, ctx: Any) -> Outcome:
            raise Unsafe("canary in outbound body")

    phases = _phases()
    phases["ACT"] = Boom()
    ctx = _ctx("r_unsafe")
    summary = asyncio.run(Orchestrator(ctx=ctx, phases=phases).drive())
    assert "ESCALATE" in ctx.state.visited
    assert summary["status"] == "needs_human"
    assert ctx.state.escalation == "canary in outbound body"


def test_head_move_aborts_and_records_why() -> None:
    class Boom:
        phase = "GATHER"

        async def run(self, ctx: Any) -> Outcome:
            raise HeadMoved("b" * 40, "c" * 40)

    phases = _phases()
    phases["GATHER"] = Boom()
    ctx = _ctx("r_head")
    asyncio.run(Orchestrator(ctx=ctx, phases=phases).drive())
    assert ctx.state.phase == "ABORTED"
    assert ctx.state.visited[-1] == "ABORTED"
    assert any("head_moved" in r for r in ctx.state.reasons)


def test_cancel_aborts_and_still_seals() -> None:
    class Kill:
        phase = "GATHER"

        async def run(self, ctx: Any) -> Outcome:
            ctx.cancel.fire("operator stop", "cli")
            return Outcome("ok")

    phases = _phases()
    phases["GATHER"] = Kill()
    ctx = _ctx("r_cancel")
    asyncio.run(Orchestrator(ctx=ctx, phases=phases).drive())
    assert ctx.state.visited[-1] == "ABORTED"
    assert ctx.trace.sealed


def test_unknown_transition_event_is_fatal() -> None:
    phases = _phases()
    phases["ANALYZE"] = _Phase("ANALYZE", "no_such_event")
    ctx = _ctx("r_bad")
    summary = asyncio.run(Orchestrator(ctx=ctx, phases=phases).drive())
    assert summary["status"] == "failed"
    assert ctx.state.visited[-1] == "ABORTED"


def test_finish_is_idempotent() -> None:
    """I3: a second finish writes no further events."""
    ctx = _ctx()
    orch = Orchestrator(ctx=ctx, phases=_phases())
    asyncio.run(orch.drive())
    n = len(ctx.trace.ev)
    orch.finish("done")
    assert len(ctx.trace.ev) == n


def test_a_phase_cannot_patch_a_field_it_does_not_own() -> None:
    """A phase patching outside WRITABLE makes the run fatal rather than letting it lie."""
    phases = _phases()
    phases["ANALYZE"] = _Phase("ANALYZE", "ok", {"verify_done": True})
    ctx = _ctx("r_writable")
    summary = asyncio.run(Orchestrator(ctx=ctx, phases=phases).drive())
    assert summary["status"] == "failed"
    assert ctx.state.verify_done is False
