"""R-REPEAT and R-EXEC-NOSANDBOX: two DENY rules that could not do their job (README "honest limits").

R-REPEAT (row 9) compared a digest of the argument KEYS -- `sorted(dict)` yields keys -- against a list
nothing ever supplied. R-EXEC-NOSANDBOX (row 12) said an absent sandbox fact means "no sandbox" and then
compared `str(kind) == "none"`, so `None`, a typo or an unknown kind was ALLOWED, while the context
claimed "docker" whether or not a container existed.

The tests go through the real engine, and for R-REPEAT through the real dispatcher, because a rule that
passes its unit test with a hand-built context and never receives that context in production is exactly
the defect being fixed.
"""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from typing import Any

import pytest

from vigil.models import PolicyContext, ProposedCall, ToolSpec
from vigil.policy.engine import PolicyEngine
from vigil.tools.schemas import SubmitReviewArgs


# --------------------------------------------------------------------------- #
# R-REPEAT: the key                                                            #
# --------------------------------------------------------------------------- #
class _Args:
    def __init__(self, **values: Any) -> None:
        self._values = values

    def model_dump(self, mode: str = "python") -> dict[str, Any]:
        return dict(self._values)


def test_the_repeat_key_depends_on_argument_values_not_only_names() -> None:
    """The old digest sorted the dict, i.e. hashed its keys: every call to a tool collided."""
    from vigil.policy.engine import repeat_key

    a = repeat_key("t", None, _Args(path="a.py", line=1))
    b = repeat_key("t", None, _Args(path="b.py", line=1))
    assert a != b
    assert a == repeat_key("t", None, _Args(line=1, path="a.py")), "key order must not matter"
    assert repeat_key("u", None, _Args(path="a.py", line=1)) != a, "the tool is part of the identity"


def test_the_repeat_key_falls_back_to_the_raw_call_arguments() -> None:
    from vigil.policy.engine import repeat_key

    call = ProposedCall(
        call_id="c_0001", tool="t", args={"x": 1}, phase="ACT", origin="code", rationale="r", plan_step=None
    )
    assert repeat_key("t", call, None) == repeat_key("t", None, _Args(x=1))


# --------------------------------------------------------------------------- #
# R-REPEAT: through the real dispatcher                                        #
# --------------------------------------------------------------------------- #
def _act_context() -> Any:
    from vigil.config import load_settings
    from vigil.forge.fake import FixtureForge, load_fixture
    from vigil.models import Trigger
    from vigil.runs import build_run
    from vigil.runtime import ToolDeps

    fx = load_fixture("fx01")
    # The production registry, exactly as build_run wires it.
    wired = build_run(
        settings=load_settings({}),
        trigger=Trigger(kind="eval", repo=fx.repo, pr=fx.pr, head_sha=fx.head_sha, mode="offline"),
        deps=ToolDeps(forge=FixtureForge(fx)),
        trace_path=Path(tempfile.mkdtemp()) / "run.jsonl",
    )
    ctx = wired.ctx
    ctx.state = ctx.state.model_copy(
        update={
            "phase": "ACT",
            "pr": fx.snapshot(),
            "verify_done": True,
            "plan": [{"id": "S6", "tools": ["stage_review"]}],
        }
    )
    return ctx, fx


def _oversized_stage(ctx: Any, fx: Any, *, n: int) -> ProposedCall:
    comments = [
        {"path": "src/app/diagnostics.py", "line": 15, "side": "RIGHT", "body": f"c{i}", "finding_ids": []}
        for i in range(n)
    ]
    return ctx.new_call(
        "stage_review",
        {"commit_id": fx.head_sha, "comments": comments, "summary_md": "s", "accept_heads": [fx.head_sha]},
        rationale="test",
        plan_step="S6",
    )


def test_an_identical_denied_call_is_denied_again_as_a_repeat() -> None:
    ctx, fx = _act_context()
    cap = ctx.comment_cap()
    first = asyncio.run(ctx.dispatch(_oversized_stage(ctx, fx, n=cap + 1)))
    assert first.status == "denied" and first.rule_id == "R-REVIEW-SIZE", first
    assert len(ctx.denied_calls) == 1

    again = asyncio.run(ctx.dispatch(_oversized_stage(ctx, fx, n=cap + 1)))
    assert again.status == "denied" and again.rule_id == "R-REPEAT", again

    different = asyncio.run(ctx.dispatch(_oversized_stage(ctx, fx, n=cap + 2)))
    assert different.rule_id == "R-REVIEW-SIZE", "a different request is judged on its own merits"


# --------------------------------------------------------------------------- #
# R-EXEC-NOSANDBOX                                                             #
# --------------------------------------------------------------------------- #
def _exec_spec() -> ToolSpec:
    return ToolSpec(
        name="exec_tests",
        capability="EXEC",
        blast="SANDBOX",
        reversible=True,
        idempotent=True,
        allowed_phases=frozenset({"VERIFY"}),
        input_model=SubmitReviewArgs,
        output_model=SubmitReviewArgs,
        timeout_s=1.0,
        owner_module="TEST",
    )


def _exec_ctx(**kw: Any) -> PolicyContext:
    return PolicyContext(
        run_id="r_1",
        phase="VERIFY",
        repo="o/r",
        pr=1,
        base_config={},
        counters={},
        tests_green_after_patch=None,
        trusted_plan=["S5"],
        approvals=None,
        plan_tools={"S5": ["exec_tests"]},
        **kw,
    )


def _exec_call() -> ProposedCall:
    return ProposedCall(
        call_id="c_0001",
        tool="exec_tests",
        args={},
        phase="VERIFY",
        origin="code",
        rationale="t",
        plan_step="S5",
    )


def test_the_policy_context_no_longer_assumes_a_container() -> None:
    assert PolicyContext.model_fields["sandbox_kind"].default == "none"
    dec = PolicyEngine().check(_exec_spec(), _exec_call(), _exec_ctx())
    assert dec.kind == "DENY" and dec.rule_id == "R-EXEC-NOSANDBOX"


@pytest.mark.parametrize("kind", ["none", "None", "", "firecracker", "dockerr", "NONE "])
def test_an_unknown_or_absent_sandbox_is_denied(kind: str) -> None:
    dec = PolicyEngine().check(_exec_spec(), _exec_call(), _exec_ctx(sandbox_kind=kind))
    assert dec.rule_id == "R-EXEC-NOSANDBOX", (kind, dec)


@pytest.mark.parametrize("kind", ["docker", "process"])
def test_a_known_sandbox_may_execute(kind: str) -> None:
    dec = PolicyEngine().check(_exec_spec(), _exec_call(), _exec_ctx(sandbox_kind=kind))
    assert dec.kind == "ALLOW" and dec.rule_id == "R-EXEC"


def test_the_allowlist_is_exactly_the_documented_kinds() -> None:
    from vigil.policy.engine import EXEC_SANDBOX_KINDS

    assert frozenset({"docker", "process"}) == EXEC_SANDBOX_KINDS


def test_the_run_reports_the_sandbox_actually_attached() -> None:
    ctx, _ = _act_context()
    assert ctx.policy_context().sandbox_kind == "none", "no sandbox attached means none, not docker"

    class _Caps:
        kind = "docker"

    class _Sandbox:
        def caps(self) -> _Caps:
            return _Caps()

    class _Broken:
        def caps(self) -> Any:
            raise RuntimeError("cannot describe itself")

    ctx.deps.sandbox = _Sandbox()
    assert ctx.policy_context().sandbox_kind == "docker"
    ctx.deps.sandbox = _Broken()
    assert ctx.policy_context().sandbox_kind == "none"
