"""The compensation path, end to end: a policy-checked tool, the in-flight window, and shadow mode.

Three gaps from the 29 Nov honest-limits table, each driven through the REAL pipeline:

* R-DISCARD could not fire: no `discard_review` tool existed and the rule read a field PolicyFacts does
  not declare. The abort path called the forge directly, so withdrawing a review bypassed the policy
  engine and left no tool call in the trace.
* A kill that cancels the stage call BEFORE the forge answers left the outcome unknown: the review may
  exist, and no id was ever seen. The abort path now reconciles by the marker every review carries.
* ShadowForge delegated every unknown name to the real forge, so most writes leaked in shadow mode.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path
from typing import Any

import pytest

from vigil.config import load_settings
from vigil.forge.fake import FixtureForge, load_fixture
from vigil.models import Trigger
from vigil.runs import build_run
from vigil.runtime import ToolDeps


def _drive(forge: Any) -> tuple[dict[str, Any], Any, list[dict[str, Any]]]:
    fx = forge.fixture
    path = Path(tempfile.mkdtemp()) / "run.jsonl"
    wired = build_run(
        settings=load_settings({}).model_copy(update={"compensation_timeout_s": 5}),
        trigger=Trigger(kind="eval", repo=fx.repo, pr=fx.pr, head_sha=fx.head_sha, mode="offline"),
        deps=ToolDeps(forge=forge),
        trace_path=path,
    )
    forge.token = wired.cancel
    summary = asyncio.run(wired.drive())
    events = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]
    return summary, wired.ctx.state, events


def _decisions(events: list[dict[str, Any]], tool: str) -> list[dict[str, Any]]:
    return [e["data"] for e in events if e["kind"] == "policy_decision" and e["data"].get("tool") == tool]


class _KillOnStage(FixtureForge):
    token: Any = None

    async def create_pending_review(self, draft: Any) -> Any:
        handle = await super().create_pending_review(draft)
        self.token.fire("operator pressed KILL", "cli", actor="test")
        return handle


class _KillWhileTheResponseIsInFlight(FixtureForge):
    """The forge CREATES the review, then the kill lands before its answer reaches the run."""

    token: Any = None

    async def create_pending_review(self, draft: Any) -> Any:
        handle = await super().create_pending_review(draft)
        self.token.fire("operator pressed KILL", "cli", actor="test")
        await asyncio.sleep(30)  # the response never arrives: the run must not wait for it
        return handle


def test_the_withdrawal_is_a_tool_call_allowed_by_r_discard() -> None:
    forge = _KillOnStage(load_fixture("fx01"))
    summary, state, events = _drive(forge)
    decisions = _decisions(events, "discard_review")
    assert [d["rule_id"] for d in decisions] == ["R-DISCARD"], decisions
    assert decisions[0]["decision"] == "ALLOW"
    calls = [e["data"] for e in events if e["kind"] == "tool_call" and e["data"]["tool"] == "discard_review"]
    assert calls[-1]["status"] == "ok" and calls[-1]["origin"] == "code"
    assert forge.pending_reviews == [] and summary["status"] == "aborted"
    assert getattr(state.review, "state", None) == "DISCARDED"


def test_an_in_flight_stage_is_reconciled_by_marker_and_withdrawn() -> None:
    forge = _KillWhileTheResponseIsInFlight(load_fixture("fx01"))
    summary, _, events = _drive(forge)
    assert forge.called("create_pending_review") == 1, "precondition: the forge created the review"
    assert forge.called("find_pending_reviews") == 1, "the abort path must ask the forge"
    found = [
        e["data"]
        for e in events
        if e["kind"] == "compensation_write" and e["data"]["route"] == "find_pending_reviews"
    ]
    assert found and found[0]["found"] == ["rev_1"], found
    assert forge.pending_reviews == [], "the review created in the unknown window must be withdrawn"
    assert forge.submitted == []
    assert "review_outcome_unknown" not in summary["reasons"]
    assert summary["status"] == "aborted"


def test_a_forge_that_cannot_search_leaves_the_outcome_stated_as_unknown() -> None:
    class _NoSearch(_KillWhileTheResponseIsInFlight):
        find_pending_reviews = None  # type: ignore[assignment]

    summary, _, _ = _drive(_NoSearch(load_fixture("fx01")))
    assert "review_outcome_unknown" in summary["reasons"], summary["reasons"]


def test_r_discard_refuses_a_review_this_run_did_not_stage() -> None:
    from vigil.models import PolicyContext, ProposedCall
    from vigil.policy.engine import PolicyEngine
    from vigil.tools.registry import ToolRegistry
    from vigil.tools.review_tools import register_review_tools
    from vigil.tools.schemas import DiscardReviewArgs

    reg = ToolRegistry()
    register_review_tools(reg)
    spec = reg.get("discard_review").spec
    ctx = PolicyContext(
        run_id="r",
        phase="ABORTED",
        repo="o/r",
        pr=1,
        base_config={},
        counters={},
        tests_green_after_patch=None,
        trusted_plan=[],
        approvals=None,
        own_review_ids=["rev_1"],
    )

    def decide(rid: str, origin: str = "code") -> str:
        call = ProposedCall(
            call_id="c_1",
            tool="discard_review",
            args={"review_id": rid},
            phase="ABORTED",
            origin=origin,
            rationale="t",
            plan_step=None,
        )  # type: ignore[arg-type]
        return PolicyEngine().check(spec, call, ctx, args=DiscardReviewArgs(review_id=rid)).rule_id

    assert decide("rev_1") == "R-DISCARD"
    assert decide("rev_999") == "R-DISCARD-OTHER", "another review -- a human's -- must never be withdrawn"
    assert decide("rev_1", origin="llm") == "R-DISCARD-OTHER", "a model may never originate a discard"


@pytest.mark.parametrize(
    "write", ["upsert_check_run", "add_labels", "request_reviewers", "open_issue", "open_pr"]
)
def test_shadow_mode_records_every_protocol_write_and_performs_none(write: str) -> None:
    from vigil.shadow.forge import ShadowForge

    inner = FixtureForge(load_fixture("fx01"))
    shadow = ShadowForge(inner)
    args = {
        "upsert_check_run": ("o/r", "a" * 40, type("Run", (), {"state": "pending", "description": "d"})()),
        "add_labels": ("o/r", 1, ["x"]),
        "request_reviewers": ("o/r", 1, ["u"]),
        "open_issue": ("o/r", "t", "b"),
        "open_pr": ("o/r", "h", "b", "t", "body"),
    }[write]
    asyncio.run(getattr(shadow, write)(*args))
    assert inner.called(write) == 0, f"{write} reached the real forge in shadow mode"
    assert shadow.summary()["by_action"] == {write: 1}


def test_shadow_mode_refuses_an_unknown_name_instead_of_delegating_it() -> None:
    from vigil.shadow.forge import ShadowForge

    shadow = ShadowForge(FixtureForge(load_fixture("fx01")))
    with pytest.raises(AttributeError):
        _ = shadow.some_future_write
    assert asyncio.run(shadow.get_pr("o/r", 1)).number == load_fixture("fx01").pr, "reads still work"
