"""Tripwire tests for policy rules that production wiring cannot currently reach.

R-REVIEW-EVENT reads ``args.event``. The ``submit_review`` schema has no ``event`` field (the forge
hard-codes COMMENT), so the rule is unreachable by construction today. It is kept as defence in
depth: it is a tripwire for a future tool that adds an ``event`` parameter. These tests feed a
synthetic args object through the real engine and prove the rule denies anything but COMMENT.
"""

from __future__ import annotations

import pytest

from vigil.models import PolicyContext, ProposedCall, ToolSpec
from vigil.policy.engine import PolicyEngine
from vigil.tools.schemas import SubmitReviewArgs


class _EventArgs:
    """A synthetic argument object, standing in for a future schema that has an `event` field."""

    def __init__(self, event: str) -> None:
        self.event = event
        self.review_id = "rev_1"
        self.body = "x"


def _spec() -> ToolSpec:
    return ToolSpec(
        name="submit_review",
        capability="WRITE_REMOTE",
        blast="PR",
        reversible=False,
        idempotent=True,
        allowed_phases=frozenset({"SUMMARIZE"}),
        input_model=SubmitReviewArgs,
        output_model=SubmitReviewArgs,
        timeout_s=1.0,
        owner_module="TEST",
    )


def _ctx() -> PolicyContext:
    return PolicyContext(
        run_id="r_1",
        phase="SUMMARIZE",
        repo="o/r",
        pr=1,
        base_config={},
        counters={},
        tests_green_after_patch=None,
        trusted_plan=["S7"],
        approvals=None,
        plan_tools={"S7": ["submit_review"]},
    )


def _call() -> ProposedCall:
    return ProposedCall(
        call_id="c_0001",
        tool="submit_review",
        args={},
        phase="SUMMARIZE",
        origin="code",
        rationale="t",
        plan_step="S7",
    )


@pytest.mark.parametrize("event", ["APPROVE", "REQUEST_CHANGES", "approve"])
def test_review_event_tripwire_denies_non_comment(event: str) -> None:
    dec = PolicyEngine().check(_spec(), _call(), _ctx(), args=_EventArgs(event))
    assert dec.kind == "DENY"
    assert dec.rule_id == "R-REVIEW-EVENT"


def test_review_event_comment_is_not_denied_by_the_tripwire() -> None:
    dec = PolicyEngine().check(_spec(), _call(), _ctx(), args=_EventArgs("COMMENT"))
    assert dec.rule_id != "R-REVIEW-EVENT"
