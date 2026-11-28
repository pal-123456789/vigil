"""MOD-01 §4.2 registry, MOD-00 §1 idempotency keys and MOD-01 §5.3 dispatcher order.

Everything here is a fake: no network, no database on disk, no Docker. The real ``ToolRegistry``
and the real ``Dispatcher`` are driven; the policy, the trace sink and the effects ledger are test
doubles, so each step of the 11-step order can be observed in isolation.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict

from vigil.budget import Budget
from vigil.cancel import CancelToken
from vigil.clock import FixedClock
from vigil.dispatch import TERMINAL_STATUSES, Dispatcher
from vigil.errors import Cancelled, InvariantViolation, TransientError
from vigil.models import (
    BudgetLimits,
    PolicyDecision,
    ProposedCall,
    RunState,
    ToolSpec,
    Trigger,
)
from vigil.policy.engine import PolicyEngine
from vigil.runtime import RunContext, ToolDeps
from vigil.tools.ids import args_digest, idem_key, should_be_idempotent
from vigil.tools.registry import ToolRegistry

RUN_ID = "r_0000000000000000"
PHASE = "ANALYZE"


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")

    n: int = 0


class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid")

    note: str = ""


def _spec(
    name: str = "read_pr",
    *,
    capability: str = "READ",
    blast: str = "NONE",
    phases: tuple[str, ...] = (PHASE,),
    timeout_s: float = 1.0,
    idempotent: bool = False,
) -> ToolSpec:
    return ToolSpec(
        name=name,
        capability=capability,  # type: ignore[arg-type]
        blast=blast,  # type: ignore[arg-type]
        reversible=True,
        idempotent=idempotent,
        allowed_phases=frozenset(phases),  # type: ignore[arg-type]
        input_model=_In,
        output_model=_Out,
        timeout_s=timeout_s,
        owner_module="TEST",
    )


def _call(
    tool: str = "read_pr", *, call_id: str = "c_0001", args: dict[str, Any] | None = None
) -> ProposedCall:
    return ProposedCall(
        call_id=call_id,
        tool=tool,
        args=args if args is not None else {"n": 0},
        phase=PHASE,  # type: ignore[arg-type]
        origin="code",
        rationale="test",
        plan_step="S1",
    )


class _Trace:
    """The trace sink: records (kind, phase, data) in order."""

    head_hash = "0" * 64

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def record(self, kind: str, phase: str, data: dict[str, Any], *, sync: bool = False) -> Any:
        event = {"kind": kind, "phase": phase, "data": data}
        self.events.append(event)
        return event

    def statuses(self) -> list[str]:
        return [e["data"]["status"] for e in self.events if e["kind"] == "tool_call"]

    def calls(self) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for e in self.events:
            if e["kind"] == "tool_call":
                out.setdefault(e["data"]["call_id"], []).append(e["data"]["status"])
        return out


class _Policy:
    """A policy double returning one fixed decision."""

    def __init__(self, decision: PolicyDecision) -> None:
        self.decision = decision
        self.seen: list[str] = []

    def check(self, spec: Any, call: Any, ctx: Any, *, args: Any = None) -> PolicyDecision:
        self.seen.append(spec.name)
        return self.decision


def _dec(kind: str, rule_id: str) -> PolicyDecision:
    return PolicyDecision(kind=kind, rule_id=rule_id, reason="double", evaluated=[rule_id])  # type: ignore[arg-type]


class _Row:
    def __init__(self, status: str, result: dict[str, Any] | None = None) -> None:
        self.status = status
        self.result = result


class _Store:
    """A list-collecting effects ledger with the real store's declared signatures.

    It used to say "the argument order the dispatcher calls", which is how the dispatcher's bug stayed
    invisible: the fake agreed with the caller instead of with the protocol, so a mismatch between the
    two could not fail a test. A fake must imitate the thing it stands in for.
    """

    def __init__(self) -> None:
        self.rows: dict[str, _Row] = {}
        self.begins: list[str] = []
        self.records: list[tuple[str, dict[str, Any] | None]] = []

    def effect_state(self, idem: str) -> _Row | None:
        return self.rows.get(idem)

    def begin_effect(
        self,
        idem: str,
        *,
        run_id: str,
        call_id: str = "",
        tool: str = "",
        args_digest: str = "",
        remote_ref: str | None = None,
    ) -> None:
        self.begins.append(idem)
        self.rows[idem] = _Row("pending")

    def record_effect(
        self,
        idem: str,
        *,
        result: dict[str, Any] | None = None,
        remote_ref: str | None = None,
        run_id: str | None = None,
    ) -> None:
        self.records.append((idem, result))
        self.rows[idem] = _Row("done", result)

    def fail_effect(self, idem: str, reason: str) -> None:
        self.rows[idem] = _Row("failed")


class _Settings:
    max_denials = 8
    max_parallel = 4


def _registry(*entries: tuple[ToolSpec, Any]) -> ToolRegistry:
    reg = ToolRegistry()
    for spec, handler in entries:
        reg.register(spec, handler)
    reg.freeze()
    return reg


def _ctx(
    *,
    store: Any = None,
    trace: _Trace | None = None,
    cancel: CancelToken | None = None,
    budget: Budget | None = None,
    phase: str = PHASE,
) -> RunContext:
    ctx = RunContext(
        run_id=RUN_ID,
        state=RunState(phase=phase),  # type: ignore[arg-type]
        settings=_Settings(),
        clock=FixedClock(0),
        cancel=cancel if cancel is not None else CancelToken(),
        budget=budget if budget is not None else Budget.from_limits(BudgetLimits()),
        trace=trace if trace is not None else _Trace(),
        store=store,
        deps=ToolDeps(),
    )
    ctx.trigger = Trigger(kind="cli", repo="acme/widgets", pr=7, mode="offline")
    return ctx


# --------------------------------------------------------------------------- #
# registry                                                                    #
# --------------------------------------------------------------------------- #
def test_duplicate_registration_raises() -> None:
    reg = ToolRegistry()
    reg.register(_spec("read_pr"), None)
    with pytest.raises(InvariantViolation) as exc:
        reg.register(_spec("read_pr"), None)
    assert exc.value.invariant == "registry"


def test_registration_after_freeze_raises() -> None:
    reg = ToolRegistry()
    reg.register(_spec("read_pr"), None)
    reg.freeze()
    assert reg.frozen is True
    with pytest.raises(InvariantViolation) as exc:
        reg.register(_spec("other"), None)
    assert exc.value.invariant == "registry"


def test_a_spec_with_no_allowed_phase_is_refused() -> None:
    reg = ToolRegistry()
    with pytest.raises(InvariantViolation) as exc:
        reg.register(_spec("read_pr", phases=()), None)
    assert exc.value.invariant == "registry"


def test_get_returns_none_for_an_unknown_tool() -> None:
    reg = _registry((_spec("read_pr"), None))
    assert reg.get("read_pr") is not None
    assert reg.get("ghost") is None
    assert "ghost" not in reg
    assert len(reg) == 1


def test_specs_and_names_are_sorted() -> None:
    reg = ToolRegistry()
    for name in ("zeta", "alpha", "mid"):
        reg.register(_spec(name), None)
    assert reg.names() == ["alpha", "mid", "zeta"]
    assert [s.name for s in reg.specs()] == ["alpha", "mid", "zeta"]
    assert [row["name"] for row in reg.table()] == ["alpha", "mid", "zeta"]


def test_digest_is_stable_and_changes_with_the_table() -> None:
    one = _registry((_spec("alpha"), None), (_spec("beta"), None))
    same = _registry((_spec("alpha"), None), (_spec("beta"), None))
    other = _registry((_spec("alpha"), None), (_spec("beta", capability="WRITE_LOCAL"), None))
    assert one.digest() == same.digest()
    assert one.digest() != other.digest()
    assert len(one.digest()) == 64


# --------------------------------------------------------------------------- #
# idempotency keys                                                            #
# --------------------------------------------------------------------------- #
def test_idem_key_is_stable_and_args_sensitive() -> None:
    ctx = _ctx()
    spec = _spec("push_fix", capability="WRITE_REMOTE")
    assert idem_key(ctx, spec, {"n": 1}) == idem_key(ctx, spec, {"n": 1})
    assert idem_key(ctx, spec, {"n": 1}) != idem_key(ctx, spec, {"n": 2})


def test_idem_key_is_blind_to_the_call_id() -> None:
    """A resume rebuilds the same key from stable inputs only -- never from a call id."""
    ctx = _ctx()
    spec = _spec("push_fix", capability="WRITE_REMOTE")
    first = _call("push_fix", call_id="c_0001", args={"n": 1})
    second = _call("push_fix", call_id="c_0042", args={"n": 1})
    assert idem_key(ctx, spec, first.args) == idem_key(ctx, spec, second.args)


def test_args_digest_is_key_order_independent() -> None:
    assert args_digest({"a": 1, "b": 2}) == args_digest({"b": 2, "a": 1})
    assert args_digest({"a": 1}) != args_digest({"a": 2})


def test_should_be_idempotent_only_for_writes() -> None:
    call = _call()
    assert should_be_idempotent(_spec("push_fix", capability="WRITE_REMOTE"), call) is True
    assert should_be_idempotent(_spec("write_file", capability="WRITE_LOCAL"), call) is True
    assert should_be_idempotent(_spec("read_pr", capability="READ"), call) is False


# --------------------------------------------------------------------------- #
# dispatcher: the decision paths                                              #
# --------------------------------------------------------------------------- #
async def test_allow_reaches_ok_through_the_real_policy_engine() -> None:
    ran: list[str] = []

    async def handler(args: _In, tctx: Any) -> _Out:
        ran.append(tctx.call_id)
        return _Out(note="done")

    # update_check_run is the only PLAN_EXEMPT tool, so the real R-PLAN does not fire.
    ctx = _ctx()
    disp = Dispatcher(
        ctx=ctx, registry=_registry((_spec("update_check_run"), handler)), policy=PolicyEngine()
    )
    result = await disp.dispatch(_call("update_check_run"))
    assert result.status == "ok"
    assert result.rule_id == "R-READ"
    assert result.payload == {"note": "done"}
    assert ran == ["c_0001"]


async def test_deny_reaches_denied() -> None:
    async def handler(args: Any, tctx: Any) -> _Out:  # pragma: no cover - must not run
        raise AssertionError("a denied call must never reach its handler")

    ctx = _ctx()
    disp = Dispatcher(
        ctx=ctx, registry=_registry((_spec(), handler)), policy=_Policy(_dec("DENY", "R-PHASE"))
    )
    result = await disp.dispatch(_call())
    assert result.status == "denied"
    assert result.rule_id == "R-PHASE"
    assert result.reason == "double"


async def test_require_approval_reaches_needs_approval() -> None:
    async def handler(args: Any, tctx: Any) -> _Out:  # pragma: no cover - must not run
        raise AssertionError("an approval-gated call must never reach its handler")

    ctx = _ctx()
    disp = Dispatcher(
        ctx=ctx,
        registry=_registry((_spec(), handler)),
        policy=_Policy(_dec("REQUIRE_APPROVAL", "R-PUSH-BIG")),
    )
    result = await disp.dispatch(_call())
    assert result.status == "needs_approval"
    assert result.rule_id == "R-PUSH-BIG"


async def test_unregistered_tool_is_denied_not_an_exception() -> None:
    ctx = _ctx()
    policy = _Policy(_dec("ALLOW", "R-READ"))
    disp = Dispatcher(ctx=ctx, registry=_registry((_spec(), None)), policy=policy)
    result = await disp.dispatch(_call("ghost"))
    assert result.status == "denied"
    assert result.rule_id == "R-DEFAULT"
    assert policy.seen == [], "policy must not be consulted for an unregistered tool"


async def test_schema_invalid_args_are_denied_by_r_schema() -> None:
    ctx = _ctx()
    policy = _Policy(_dec("ALLOW", "R-READ"))
    disp = Dispatcher(ctx=ctx, registry=_registry((_spec(), None)), policy=policy)
    result = await disp.dispatch(_call("read_pr", args={"n": "not-an-int"}))
    assert result.status == "denied"
    assert result.rule_id == "R-SCHEMA"
    assert policy.seen == [], "policy must not be consulted for schema-invalid args"


async def test_handler_transient_error_becomes_error_with_the_class_name() -> None:
    async def handler(args: Any, tctx: Any) -> _Out:
        raise TransientError("forge", 503, "upstream is down")

    ctx = _ctx()
    disp = Dispatcher(
        ctx=ctx, registry=_registry((_spec(), handler)), policy=_Policy(_dec("ALLOW", "R-READ"))
    )
    result = await disp.dispatch(_call())
    assert result.status == "error"
    assert result.reason == "TransientError"


async def test_handler_exceeding_its_timeout_becomes_error_timeout() -> None:
    started: list[str] = []

    async def handler(args: Any, tctx: Any) -> _Out:
        started.append(tctx.call_id)
        await asyncio.sleep(5.0)
        return _Out(note="too late")  # pragma: no cover - the timeout wins

    ctx = _ctx()
    spec = _spec(timeout_s=0.05)
    disp = Dispatcher(ctx=ctx, registry=_registry((spec, handler)), policy=_Policy(_dec("ALLOW", "R-READ")))
    result = await disp.dispatch(_call())
    assert result.status == "error"
    assert result.reason == "timeout"
    assert started == ["c_0001"]


async def test_a_kill_fired_before_dispatch_never_starts_the_handler() -> None:
    ran: list[str] = []

    async def handler(args: Any, tctx: Any) -> _Out:
        ran.append(tctx.call_id)
        return _Out(note="ran")

    cancel = CancelToken()
    cancel.fire("operator stop", "cli")
    trace = _Trace()
    ctx = _ctx(trace=trace, cancel=cancel)
    disp = Dispatcher(
        ctx=ctx, registry=_registry((_spec(), handler)), policy=_Policy(_dec("ALLOW", "R-READ"))
    )

    with pytest.raises(Cancelled):
        await disp.dispatch(_call())

    assert ran == [], "the handler must never start after a fire"
    statuses = trace.statuses()
    assert statuses[0] == "proposed"
    assert "ok" not in statuses
    assert "not_started" in statuses


async def test_a_remote_write_is_skipped_the_second_time_and_runs_once() -> None:
    ran: list[str] = []

    async def handler(args: Any, tctx: Any) -> _Out:
        ran.append(tctx.call_id)
        return _Out(note="written")

    store = _Store()
    ctx = _ctx(store=store)
    spec = _spec("push_fix", capability="WRITE_REMOTE")
    disp = Dispatcher(
        ctx=ctx, registry=_registry((spec, handler)), policy=_Policy(_dec("ALLOW", "R-PUSH")), store=store
    )
    call = _call("push_fix")

    first = await disp.dispatch(call)
    second = await disp.dispatch(_call("push_fix", call_id="c_0002"))

    assert first.status == "ok"
    assert second.status == "skipped"
    assert second.reason == "effect_done"
    assert second.payload == {"note": "written"}
    assert ran == ["c_0001"], "the effect must be performed exactly once"
    assert len(store.begins) == 1
    assert len(store.records) == 1


# --------------------------------------------------------------------------- #
# dispatcher: I10 and fan-out order                                           #
# --------------------------------------------------------------------------- #
async def test_i10_every_call_gets_one_proposed_and_one_terminal_status() -> None:
    async def handler(args: Any, tctx: Any) -> _Out:
        return _Out(note=tctx.call_id)

    trace = _Trace()
    ctx = _ctx(trace=trace)
    disp = Dispatcher(
        ctx=ctx, registry=_registry((_spec(), handler)), policy=_Policy(_dec("ALLOW", "R-READ"))
    )
    calls = [_call(call_id=f"c_{i:04d}") for i in (1, 2, 3)]

    results = await disp.dispatch_many(calls, max_parallel=3)

    statuses = trace.statuses()
    assert statuses.count("proposed") == 3
    terminal = [s for s in statuses if s in TERMINAL_STATUSES]
    assert len(terminal) == 3
    assert all(s in TERMINAL_STATUSES for s in terminal)
    assert all(r.status in TERMINAL_STATUSES for r in results)

    per_call = trace.calls()
    assert sorted(per_call) == ["c_0001", "c_0002", "c_0003"]
    for call_id, seen in per_call.items():
        assert seen.count("proposed") == 1, call_id
        assert sum(1 for s in seen if s in TERMINAL_STATUSES) == 1, call_id


async def test_dispatch_many_returns_results_in_input_order() -> None:
    delays = {"c_0001": 0.03, "c_0002": 0.02, "c_0003": 0.01}

    async def handler(args: Any, tctx: Any) -> _Out:
        await asyncio.sleep(delays[tctx.call_id])  # the last call finishes first
        return _Out(note=tctx.call_id)

    ctx = _ctx()
    disp = Dispatcher(
        ctx=ctx, registry=_registry((_spec(), handler)), policy=_Policy(_dec("ALLOW", "R-READ"))
    )
    calls = [_call(call_id=f"c_{i:04d}") for i in (1, 2, 3)]

    results = await disp.dispatch_many(calls, max_parallel=3)

    assert [r.call_id for r in results] == ["c_0001", "c_0002", "c_0003"]
    assert [r.payload["note"] for r in results if r.payload] == ["c_0001", "c_0002", "c_0003"]
