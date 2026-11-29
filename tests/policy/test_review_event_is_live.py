"""R-REVIEW-EVENT fires through the REAL dispatcher: an APPROVE is denied before any handler runs.

It was a tripwire until 29 Nov -- `submit_review` had no `event` argument, so the rule could never see
one. Now the argument exists, the schema deliberately accepts any short string, and three independent
layers refuse anything but COMMENT: this policy rule, the handler, and the GitHub forge (which can only
send COMMENT). Each layer is tested on its own.
"""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from typing import Any

import pytest

from vigil.config import load_settings
from vigil.forge.fake import FixtureForge, load_fixture
from vigil.models import Trigger
from vigil.runs import build_run
from vigil.runtime import ToolDeps


def _summarize_context() -> tuple[Any, FixtureForge]:
    fx = load_fixture("fx01")
    forge = FixtureForge(fx)
    wired = build_run(
        settings=load_settings({}),
        trigger=Trigger(kind="eval", repo=fx.repo, pr=fx.pr, head_sha=fx.head_sha, mode="offline"),
        deps=ToolDeps(forge=forge),
        trace_path=Path(tempfile.mkdtemp()) / "run.jsonl",
    )
    ctx = wired.ctx
    ctx.state = ctx.state.model_copy(
        update={
            "phase": "SUMMARIZE",
            "pr": fx.snapshot(),
            "verify_done": True,
            "plan": [{"id": "S7", "tools": ["submit_review"]}],
        }
    )
    return ctx, forge


def _submit(ctx: Any, event: str) -> Any:
    call = ctx.new_call(
        "submit_review",
        {"review_id": "rev_1", "body": "b", "comments": 0, "accept_heads": [], "event": event},
        rationale="test",
        plan_step="S7",
    )
    return asyncio.run(ctx.dispatch(call))


@pytest.mark.parametrize("event", ["APPROVE", "REQUEST_CHANGES", "approve", "DISMISS"])
def test_a_non_comment_event_is_denied_by_r_review_event(event: str) -> None:
    ctx, forge = _summarize_context()
    out = _submit(ctx, event)
    assert out.status == "denied" and out.rule_id == "R-REVIEW-EVENT", out
    assert forge.called("submit_review") == 0, "the forge must never see it"


def test_comment_is_not_refused_by_r_review_event() -> None:
    ctx, _ = _summarize_context()
    assert _submit(ctx, "COMMENT").rule_id != "R-REVIEW-EVENT"


def test_the_handler_refuses_even_if_the_policy_were_bypassed() -> None:
    from vigil.errors import PermanentError
    from vigil.runtime import ToolCtx
    from vigil.tools.review_tools import submit_review
    from vigil.tools.schemas import SubmitReviewArgs

    ctx, forge = _summarize_context()
    tctx = ToolCtx(run_id="r", call_id="c", phase="SUMMARIZE", repo="o/r", pr=1, cancel=None, deps=ctx.deps)
    with pytest.raises(PermanentError, match="only ever submits COMMENT"):
        asyncio.run(submit_review(SubmitReviewArgs(review_id="rev_1", body="b", event="APPROVE"), tctx))
    assert forge.called("submit_review") == 0


def test_a_normal_run_submits_with_event_comment() -> None:
    import json

    fx = load_fixture("fx01")
    path = Path(tempfile.mkdtemp()) / "run.jsonl"
    wired = build_run(
        settings=load_settings({}),
        trigger=Trigger(kind="eval", repo=fx.repo, pr=fx.pr, head_sha=fx.head_sha, mode="offline"),
        deps=ToolDeps(forge=FixtureForge(fx)),
        trace_path=path,
    )
    assert asyncio.run(wired.drive())["status"] == "done"
    calls = [
        json.loads(x)["data"] for x in path.read_text(encoding="utf-8").splitlines() if '"submit_review"' in x
    ]
    assert any(c.get("args", {}).get("event") == "COMMENT" for c in calls if isinstance(c.get("args"), dict))
