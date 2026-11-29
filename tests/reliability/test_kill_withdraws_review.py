"""A kill after the review is staged must WITHDRAW it, not just stop (Best Kill Switch, compensation).

ACT stages the review as PENDING and SUMMARIZE submits it. The split exists so a kill between the two
can be undone. Until 29 Nov the abort path only recorded `cancelled`: the staged review stayed on the
forge, never published and never withdrawn. These tests drive the REAL pipeline, fire the kill at the
worst moment (the instant the forge accepts the staged review), and assert on the FORGE, which is
where "nothing was left behind" is a fact rather than a claim.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import time
from pathlib import Path
from typing import Any

from vigil.config import load_settings
from vigil.errors import PermanentError
from vigil.forge.fake import FixtureForge, load_fixture
from vigil.models import Trigger
from vigil.runs import build_run
from vigil.runtime import ToolDeps
from vigil.trace.writer import verify_file


class _KillOnStage(FixtureForge):
    """Fires the run's kill token the moment the forge accepts the staged review."""

    token: Any = None

    async def create_pending_review(self, draft: Any) -> Any:
        handle = await super().create_pending_review(draft)
        self.token.fire("operator pressed KILL", "cli", actor="test")
        return handle


class _KillOnStageDeleteFails(_KillOnStage):
    async def delete_pending_review(self, handle: Any) -> None:
        self._rec("delete_pending_review", review_id=str(handle.review_id))
        raise PermanentError("forge", 502, "forge unavailable")


class _KillOnStageDeleteHangs(_KillOnStage):
    async def delete_pending_review(self, handle: Any) -> None:
        self._rec("delete_pending_review", review_id=str(handle.review_id))
        await asyncio.sleep(60)


def _drive(
    forge: _KillOnStage, *, compensation_timeout_s: int = 10
) -> tuple[dict[str, Any], Any, list[dict[str, Any]], Path]:
    fx = forge.fixture
    settings = load_settings({}).model_copy(update={"compensation_timeout_s": compensation_timeout_s})
    tmp = Path(tempfile.mkdtemp())
    path = tmp / "run.jsonl"
    wired = build_run(
        settings=settings,
        trigger=Trigger(kind="eval", repo=fx.repo, pr=fx.pr, head_sha=fx.head_sha, mode="offline"),
        deps=ToolDeps(forge=forge),
        trace_path=path,
    )
    forge.token = wired.cancel
    summary = asyncio.run(wired.drive())
    events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return summary, wired.ctx.state, events, path


def _kinds(events: list[dict[str, Any]]) -> list[str]:
    return [str(e.get("kind")) for e in events]


def _data(events: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    return [dict(e.get("data") or {}) for e in events if e.get("kind") == kind]


def test_a_kill_after_staging_deletes_the_pending_review() -> None:
    forge = _KillOnStage(load_fixture("fx01"))
    summary, state, events, path = _drive(forge)

    assert forge.called("create_pending_review") == 1, "precondition: the run must have staged a review"
    assert forge.submitted == [], "a killed run must never submit"
    assert forge.pending_reviews == [], f"the staged review was left on the forge: {forge.pending_reviews}"
    assert forge.called("delete_pending_review") == 1

    assert summary["status"] != "done", summary["status"]
    assert getattr(state.review, "state", None) == "DISCARDED", state.review
    discarded = _data(events, "review_discarded")
    assert discarded and discarded[-1]["reason"] == "cancelled", discarded
    writes = _data(events, "compensation_write")
    assert writes == [{"route": "delete_pending_review", "target": "rev_1", "ok": True}], writes
    run_end = _data(events, "run_end")[-1]
    assert run_end["review_state"] == "discarded", run_end

    kinds = _kinds(events)
    assert kinds.index("cancelled") < kinds.index("compensation_write") < kinds.index("run_end")
    assert verify_file(path)["ok"], "the compensation must be inside the sealed, verifiable chain"


def test_a_failed_withdrawal_is_recorded_and_the_run_still_seals() -> None:
    forge = _KillOnStageDeleteFails(load_fixture("fx01"))
    summary, state, events, path = _drive(forge)

    assert forge.submitted == []
    writes = _data(events, "compensation_write")
    assert len(writes) == 1 and writes[0]["ok"] is False and writes[0]["error"] == "PermanentError", writes
    assert "review_left_pending" in summary["reasons"], summary["reasons"]
    assert _data(events, "review_discarded") == [], (
        "a review that was NOT deleted must not be reported discarded"
    )
    assert getattr(state.review, "state", None) == "PENDING"
    assert verify_file(path)["ok"]


def test_a_hung_withdrawal_is_bounded_by_the_compensation_timeout() -> None:
    forge = _KillOnStageDeleteHangs(load_fixture("fx01"))
    t0 = time.monotonic()
    summary, _, events, path = _drive(forge, compensation_timeout_s=1)
    elapsed = time.monotonic() - t0

    assert elapsed < 20, f"the abort path waited {elapsed:.1f}s on a hung forge"
    writes = _data(events, "compensation_write")
    assert len(writes) == 1 and writes[0]["ok"] is False and writes[0]["error"] == "TimeoutError", writes
    assert "review_left_pending" in summary["reasons"]
    assert verify_file(path)["ok"]


def test_an_uninterrupted_run_still_submits_exactly_once_and_withdraws_nothing() -> None:
    """The control: compensation must not fire on a run nobody killed."""
    forge = FixtureForge(load_fixture("fx01"))
    tmp = Path(tempfile.mkdtemp())
    fx = forge.fixture
    wired = build_run(
        settings=load_settings({}),
        trigger=Trigger(kind="eval", repo=fx.repo, pr=fx.pr, head_sha=fx.head_sha, mode="offline"),
        deps=ToolDeps(forge=forge),
        trace_path=tmp / "run.jsonl",
    )
    summary = asyncio.run(wired.drive())
    assert summary["status"] == "done"
    assert len(forge.submitted) == 1 and forge.submitted[0]["id"] == "rev_1", forge.submitted
    assert forge.called("delete_pending_review") == 0


def test_the_fake_forge_deletes_by_review_id_and_refuses_an_unknown_one() -> None:
    """The fake read `handle.id`, which ReviewHandle does not have: every delete was a silent no-op."""
    from vigil.models import ReviewDraft, ReviewHandle

    forge = FixtureForge(load_fixture("fx01"))
    draft = ReviewDraft.model_construct(comments=[], body="b")
    handle = asyncio.run(forge.create_pending_review(draft))
    asyncio.run(forge.delete_pending_review(handle))
    assert forge.pending_reviews == []
    try:
        asyncio.run(forge.delete_pending_review(ReviewHandle(review_id="rev_404", state="PENDING")))
    except PermanentError:
        pass
    else:  # pragma: no cover - the assertion is the point
        raise AssertionError("deleting a review that does not exist must fail, as the real forge does")
