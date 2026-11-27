"""MOD-01 §4.2/§5.4 budget caps and MOD-01 §4.1/§4.2.R run-context ownership rules.

``Budget`` and ``RunContext`` are driven directly with a ``FixedClock``; the store is ``None`` and
the trace is a list-collecting double, so nothing here touches a file, a network or a loop.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from vigil.budget import Budget, Reservation, q6
from vigil.cancel import CancelToken
from vigil.clock import FixedClock
from vigil.errors import BudgetExhausted, InvariantViolation
from vigil.models import BudgetLimits, RunState, Trigger
from vigil.runtime import RunContext, ToolDeps

RUN_ID = "r_0000000000000000"
PROSE_MARKER = "ZZPROSEZZ"


class _Resp:
    """The shape ``settle_llm`` reads off a provider response."""

    def __init__(
        self,
        *,
        cost_usd: float = 0.0,
        tokens_in: int = 0,
        tokens_out: int = 0,
        cache_read: int = 0,
    ) -> None:
        self.cost_usd = cost_usd
        self.tokens_in = tokens_in
        self.tokens_out = tokens_out
        self.cache_read = cache_read


class _Trace:
    def __init__(self) -> None:
        self.events: list[tuple[str, str, dict[str, object]]] = []

    def record(self, kind: str, phase: str, data: dict[str, object], *, sync: bool = False) -> object:
        self.events.append((kind, phase, data))
        return (kind, phase, data)


def _ctx(
    *,
    state: RunState | None = None,
    trace: _Trace | None = None,
    seq_start: int = 0,
    budget: Budget | None = None,
) -> RunContext:
    ctx = RunContext(
        run_id=RUN_ID,
        state=state if state is not None else RunState(phase="ANALYZE"),
        settings=None,
        clock=FixedClock(0),
        cancel=CancelToken(),
        budget=budget if budget is not None else Budget.from_limits(BudgetLimits()),
        trace=trace if trace is not None else _Trace(),
        store=None,
        deps=ToolDeps(),
        seq_start=seq_start,
    )
    ctx.trigger = Trigger(kind="cli", repo="acme/widgets", pr=7, mode="offline")
    return ctx


# --------------------------------------------------------------------------- #
# budget: money and the reservation protocol                                  #
# --------------------------------------------------------------------------- #
def test_q6_quantises_half_up_to_six_places() -> None:
    assert q6(Decimal("0.1234564")) == Decimal("0.123456")
    assert q6(Decimal("0.1234565")) == Decimal("0.123457")
    assert q6(Decimal("0.0000005")) == Decimal("0.000001")
    assert q6(Decimal("1")) == Decimal("1.000000")


def test_reserve_and_settle_quantise_cost_to_six_places() -> None:
    budget = Budget.from_limits(BudgetLimits(max_cost_usd=1.0))
    held = budget.reserve_llm(Decimal("0.1234567"), "analyze")
    assert isinstance(held, Reservation)
    assert held.usd == Decimal("0.123457")
    assert held.purpose == "analyze"
    assert budget.cost_usd == Decimal("0")

    budget.settle_llm(held, _Resp(cost_usd=0.1234567, tokens_in=10))

    assert budget.cost_usd == Decimal("0.123457")
    assert budget.llm_calls == 1
    assert budget.tokens_in == 10
    assert budget.remaining_usd == budget.cap_usd - budget.cost_usd


def test_a_second_settle_on_a_released_reservation_raises() -> None:
    budget = Budget.from_limits(BudgetLimits())
    held = budget.reserve_llm(Decimal("0.10"), "analyze")
    budget.release(held)
    assert held.released is True

    with pytest.raises(InvariantViolation) as exc:
        budget.settle_llm(held, _Resp(cost_usd=0.10))
    assert exc.value.invariant == "budget_settle_after_release"
    assert budget.cost_usd == Decimal("0")
    assert budget.llm_calls == 0

    budget.release(held)  # releasing twice is a no-op, not a double credit
    assert budget.remaining_usd == budget.cap_usd


def test_a_negative_reservation_is_refused() -> None:
    budget = Budget.from_limits(BudgetLimits())
    with pytest.raises(InvariantViolation) as exc:
        budget.reserve_llm(Decimal("-0.01"), "analyze")
    assert exc.value.invariant == "budget_negative_reservation"
    assert budget.remaining_usd == budget.cap_usd


def test_the_cost_cap_refuses_before_anything_is_spent() -> None:
    budget = Budget.from_limits(BudgetLimits(max_cost_usd=0.50))
    with pytest.raises(BudgetExhausted) as exc:
        budget.reserve_llm(Decimal("0.51"), "analyze")
    assert exc.value.cap == "cost_usd"
    assert budget.cost_usd == Decimal("0")
    assert budget.llm_calls == 0
    assert budget.exhausted_caps == ["cost_usd"]
    assert budget.exhausted is True


def test_a_held_reservation_reduces_what_new_work_can_afford() -> None:
    budget = Budget.from_limits(BudgetLimits(max_cost_usd=0.50))
    held = budget.reserve_llm(Decimal("0.30"), "analyze")
    assert budget.remaining_usd == Decimal("0.20")

    with pytest.raises(BudgetExhausted) as exc:
        budget.reserve_llm(Decimal("0.25"), "summarize")
    assert exc.value.cap == "cost_usd"

    budget.release(held)
    assert budget.remaining_usd == Decimal("0.50")


def test_the_llm_call_cap_refuses_the_next_reservation() -> None:
    """The cap counts settled calls, so it bites on the reservation after the one that reached it."""
    budget = Budget.from_limits(BudgetLimits(max_llm_calls=1))
    held = budget.reserve_llm(Decimal("0.01"), "first")
    budget.settle_llm(held, _Resp(cost_usd=0.01))
    assert budget.llm_calls == 1

    with pytest.raises(BudgetExhausted) as exc:
        budget.reserve_llm(Decimal("0.01"), "second")
    assert exc.value.cap == "llm_calls"
    assert budget.exhausted_caps == ["llm_calls"]
    assert budget.llm_calls == 1


def test_the_sandbox_seconds_cap_refuses_and_marks_the_cap() -> None:
    budget = Budget.from_limits(BudgetLimits(max_sandbox_s=10))
    budget.charge_sandbox(4.0)
    assert budget.remaining_sandbox_s() == pytest.approx(6.0)

    with pytest.raises(BudgetExhausted) as exc:
        budget.charge_sandbox(7.0)
    assert exc.value.cap == "sandbox_s"
    assert "sandbox_s" in budget.exhausted_caps
    assert budget.remaining_sandbox_s() == 0.0


def test_snapshot_and_from_snapshot_round_trip_cost_and_counters() -> None:
    limits = BudgetLimits(max_cost_usd=2.0, max_llm_calls=5, max_tool_calls=10)
    budget = Budget.from_limits(limits)
    held = budget.reserve_llm(Decimal("0.25"), "analyze")
    budget.settle_llm(held, _Resp(cost_usd=0.2, tokens_in=100, tokens_out=20))
    budget.charge_tool_call(3)
    budget.charge_step()
    budget.charge_sandbox(1.5)

    snap = budget.snapshot()
    restored = Budget.from_snapshot(limits, snap)

    assert restored.cost_usd == budget.cost_usd == Decimal("0.2")
    assert restored.llm_calls == snap.llm_calls == 1
    assert restored.tool_calls == snap.tool_calls == 3
    assert restored.tokens_in == snap.tokens_in == 100
    assert restored.tokens_out == snap.tokens_out == 20
    assert restored.sandbox_s == snap.sandbox_s == pytest.approx(1.5)
    assert restored.snapshot().steps == 1
    assert restored.remaining_usd == budget.remaining_usd


def test_inc_refuses_a_negative_delta() -> None:
    budget = Budget.from_limits(BudgetLimits())
    with pytest.raises(InvariantViolation) as exc:
        budget._inc(Decimal("-0.01"))
    assert exc.value.invariant == "budget_decrease"
    assert budget.cost_usd == Decimal("0")


# --------------------------------------------------------------------------- #
# runtime: ids, recording and state ownership                                 #
# --------------------------------------------------------------------------- #
def test_next_call_id_is_a_gapless_shared_sequence() -> None:
    ctx = _ctx()
    assert ctx.calls_issued == 0
    assert ctx.next_call_id() == "c_0001"

    first = ctx.new_call("get_pr", {"n": 1}, rationale="gather")
    assert first.call_id == "c_0002"
    assert first.phase == "ANALYZE"
    assert ctx.next_call_id() == "c_0003"
    assert ctx.calls_issued == 3


def test_next_call_id_honours_the_resume_offset() -> None:
    ctx = _ctx(seq_start=41)
    assert ctx.next_call_id() == "c_0042"
    assert ctx.next_call_id() == "c_0043"


def test_record_stamps_the_current_phase() -> None:
    trace = _Trace()
    ctx = _ctx(state=RunState(phase="VERIFY"), trace=trace)
    ctx.record("finding", {"category": "correctness"})

    kind, phase, data = trace.events[-1]
    assert (kind, phase) == ("finding", "VERIFY")
    assert data == {"category": "correctness"}


def test_mark_green_is_the_only_writer_of_the_green_digest() -> None:
    ctx = _ctx()
    digest = "d" * 64
    ctx.mark_green(digest)
    assert ctx.state.green_patch_digest == digest

    with pytest.raises(InvariantViolation):
        ctx.mark_green("")

    with pytest.raises(InvariantViolation) as exc:
        ctx.apply_patch("ANALYZE", {"green_patch_digest": "e" * 64})
    assert exc.value.invariant == "WRITABLE"
    assert ctx.state.green_patch_digest == digest


def test_apply_patch_refuses_a_field_not_writable_in_that_phase() -> None:
    ctx = _ctx(state=RunState(phase="PLAN"))
    with pytest.raises(InvariantViolation) as exc:
        ctx.apply_patch("PLAN", {"findings": []})
    assert exc.value.invariant == "WRITABLE"
    assert ctx.state.findings == []


def test_apply_patch_refuses_an_orchestrator_only_field() -> None:
    ctx = _ctx(state=RunState(phase="ACT"))
    with pytest.raises(InvariantViolation) as exc:
        ctx.apply_patch("ACT", {"counters": {"push_fix": 1}})
    assert exc.value.invariant == "WRITABLE"
    assert ctx.state.counters == {}


def test_apply_patch_refuses_an_unknown_field() -> None:
    ctx = _ctx(state=RunState(phase="ACT"))
    with pytest.raises(InvariantViolation) as exc:
        ctx.apply_patch("ACT", {"no_such_field": 1})
    assert exc.value.invariant == "WRITABLE"


def test_apply_patch_accepts_a_writable_field() -> None:
    ctx = _ctx(state=RunState(phase="PLAN"))
    patched = ctx.apply_patch("PLAN", {"reasons": ["planned"]})
    assert patched.reasons == ["planned"]
    assert ctx.state.reasons == ["planned"]


def test_an_empty_patch_is_a_no_op() -> None:
    ctx = _ctx()
    before = ctx.state
    assert ctx.apply_patch("ANALYZE", {}) is before


def test_reasons_accumulate_dedupe_and_persist() -> None:
    ctx = _ctx()
    returned = ctx.reasons("budget exhausted", "verify skipped")
    assert ctx.state.reasons == ["budget exhausted", "verify skipped"]
    assert returned.reasons == ctx.state.reasons

    ctx.reasons("verify skipped", "needs human", "")
    assert ctx.state.reasons == ["budget exhausted", "verify skipped", "needs human"]
    assert ctx.state.reasons.count("verify skipped") == 1


def test_degraded_records_each_capability_once_and_persists() -> None:
    ctx = _ctx()
    ctx.degraded("llm")
    ctx.degraded("llm")
    returned = ctx.degraded("verify")

    assert ctx.state.degraded_caps == ["llm", "verify"]
    assert returned.degraded_caps == ["llm", "verify"]


def test_policy_context_is_built_from_typed_state_only() -> None:
    state = RunState(
        phase="VERIFY",
        counters={"push_fix": 2},
        plan=[{"id": "S1", "objective": "gather"}, {"id": "S2"}],
        green_patch_digest="d" * 64,
        reasons=[PROSE_MARKER],
        escalation=PROSE_MARKER,
    )
    ctx = _ctx(state=state)
    policy_ctx = ctx.policy_context()

    assert policy_ctx.phase == "VERIFY"
    assert policy_ctx.repo == "acme/widgets"
    assert policy_ctx.pr == 7
    assert policy_ctx.counters == {"push_fix": 2}
    assert policy_ctx.tests_green_after_patch is True
    assert policy_ctx.trusted_plan == ["S1", "S2"]
    assert policy_ctx.approvals is None
    assert policy_ctx.now_ms == 0
    assert PROSE_MARKER not in policy_ctx.model_dump_json(), "prose reached the policy context"


def test_policy_context_reports_not_green_without_a_digest() -> None:
    ctx = _ctx(state=RunState(phase="ANALYZE", reasons=[PROSE_MARKER]))
    policy_ctx = ctx.policy_context()
    assert policy_ctx.tests_green_after_patch is False
    assert policy_ctx.trusted_plan == []
    assert PROSE_MARKER not in policy_ctx.model_dump_json()
