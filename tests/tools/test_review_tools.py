"""Tests for the review-staging tools (`vigil.tools.review_tools`, MOD-09).

`stage_review` creates the pending review and `submit_review` publishes it. Those are the only two
tools that write to a human's pull request, so what matters is exactly what reaches the forge:

* the draft the forge receives is built from the tool arguments and the run context, nothing else;
* the summary and comment bodies (which carry the disclosure footer and the hidden `vigil:` markers)
  are forwarded byte for byte -- the tools must neither drop nor rewrite them;
* a forge that spells the id `id` rather than `review_id`, or the state in lower case, is tolerated;
* no forge bound is a `PermanentError`, never a silent no-op;
* the argument models refuse unsafe input before a handler can run (bad sha, extra keys such as an
  `event` that would turn a COMMENT review into an approval, too many comments);
* the registration pins the capability and the phases that may call each tool.

Footer and marker enforcement is NOT in this module (it lives in review composition and policy), so
these tests assert only that the tools preserve what they are given.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from vigil.errors import InvariantViolation, PermanentError, TransientError
from vigil.forge.fake import FixtureForge, load_fixture
from vigil.models import ReviewHandle
from vigil.runtime import ToolCtx, ToolDeps
from vigil.tools.registry import ToolRegistry
from vigil.tools.review_tools import WRITE_PHASES, register_review_tools, stage_review, submit_review
from vigil.tools.schemas import (
    ReviewCommentArg,
    StageReviewArgs,
    StageReviewResult,
    SubmitReviewArgs,
    SubmitReviewResult,
)

SHA = "a" * 40
FOOTER = "\n\n---\n_Reviewed by Vigil, an automated agent. <!-- vigil:run=r_1 -->_"


class _Forge:
    """A recording forge that returns whatever handle it is told to."""

    def __init__(self, staged: Any = None, submitted: Any = None, error: BaseException | None = None) -> None:
        self.staged = staged if staged is not None else ReviewHandle(review_id="rev_9", state="PENDING")
        self.submitted = submitted
        self.error = error
        self.drafts: list[Any] = []
        self.submits: list[tuple[Any, str, frozenset[str]]] = []

    async def create_pending_review(self, draft: Any) -> Any:
        if self.error:
            raise self.error
        self.drafts.append(draft)
        return self.staged

    async def submit_review(self, handle: Any, body: str, *, accept_heads: Any = None, **_: Any) -> Any:
        if self.error:
            raise self.error
        self.submits.append((handle, body, accept_heads))
        return self.submitted if self.submitted is not None else handle


def _ctx(forge: Any, *, idem_key: str | None = "idem-1") -> ToolCtx:
    return ToolCtx(
        run_id="r_1",
        call_id="c_1",
        phase="ACT",
        repo="o/r",
        pr=42,
        cancel=None,
        deps=ToolDeps(forge=forge),
        idem_key=idem_key,
    )


def _args(**overrides: Any) -> StageReviewArgs:
    base: dict[str, Any] = {
        "commit_id": SHA,
        "summary_md": "Summary." + FOOTER,
        "comments": [
            ReviewCommentArg(path="a.py", line=3, body="first <!-- vigil:f=f1 -->", finding_ids=["f1"]),
            ReviewCommentArg(path="b.py", line=9, side="LEFT", body="second"),
        ],
    }
    return StageReviewArgs(**{**base, **overrides})


# --------------------------------------------------------------------------- #
# stage_review
# --------------------------------------------------------------------------- #
async def test_stage_without_a_forge_is_a_permanent_error() -> None:
    with pytest.raises(PermanentError) as caught:
        await stage_review(_args(), _ctx(None))
    assert caught.value.dep == "forge"
    assert "no forge bound" in str(caught.value)


async def test_stage_builds_the_draft_from_arguments_and_context() -> None:
    forge = _Forge()
    await stage_review(_args(accept_heads=[SHA]), _ctx(forge))
    (draft,) = forge.drafts
    assert (draft.commit_id, draft.repo, draft.pr, draft.idem_key) == (SHA, "o/r", 42, "idem-1")
    assert draft.accept_heads == [SHA]
    assert [(c.path, c.line, c.side, c.finding_ids) for c in draft.comments] == [
        ("a.py", 3, "RIGHT", ["f1"]),
        ("b.py", 9, "LEFT", []),
    ]
    assert all(c.start_line is None and c.start_side is None for c in draft.comments)


async def test_stage_forwards_footer_and_markers_verbatim() -> None:
    """The disclosure footer and hidden markers are what make a review attributable and reconcilable."""
    forge = _Forge()
    await stage_review(_args(), _ctx(forge))
    (draft,) = forge.drafts
    assert draft.summary_md == "Summary." + FOOTER
    assert draft.comments[0].body == "first <!-- vigil:f=f1 -->"


async def test_stage_with_no_idem_key_sends_an_empty_one() -> None:
    forge = _Forge()
    await stage_review(_args(), _ctx(forge, idem_key=None))
    assert forge.drafts[0].idem_key == ""


async def test_stage_reports_the_handle_and_comment_count() -> None:
    out = await stage_review(_args(), _ctx(_Forge()))
    assert out == StageReviewResult(review_id="rev_9", comments=2, state="PENDING")


async def test_stage_with_only_a_summary_still_stages() -> None:
    forge = _Forge()
    out = await stage_review(_args(comments=[]), _ctx(forge))
    assert out.comments == 0 and len(forge.drafts) == 1


async def test_stage_drops_comments_with_no_anchor_and_counts_only_what_was_sent() -> None:
    """A comment without path or line cannot be posted (GitHub rejects it). The count the run records
    must be the number actually staged, not the number requested."""
    good = ReviewCommentArg(path="a.py", line=1, body="ok")
    no_path = ReviewCommentArg.model_construct(path="", line=4, side="RIGHT", body="x", finding_ids=[])
    no_line = ReviewCommentArg.model_construct(path="b.py", line=0, side="RIGHT", body="x", finding_ids=[])
    forge = _Forge()
    out = await stage_review(_args(comments=[no_path, good, no_line]), _ctx(forge))
    assert [c.path for c in forge.drafts[0].comments] == ["a.py"]
    assert out.comments == 1


@pytest.mark.parametrize(
    ("handle", "review_id", "state"),
    [
        (SimpleNamespace(review_id=1234, state="PENDING"), "1234", "PENDING"),
        (SimpleNamespace(id="rev_x", state="pending"), "rev_x", "PENDING"),
        (SimpleNamespace(review_id="rev_y"), "rev_y", "PENDING"),
        (SimpleNamespace(review_id="", id="rev_z", state=None), "rev_z", "PENDING"),
    ],
)
async def test_stage_accepts_either_spelling_of_the_id_and_normalises_state(
    handle: Any, review_id: str, state: str
) -> None:
    out = await stage_review(_args(), _ctx(_Forge(staged=handle)))
    assert (out.review_id, out.state) == (review_id, state)


async def test_a_forge_failure_propagates_unchanged() -> None:
    boom = TransientError("github", 503, "unavailable")
    forge = _Forge(error=boom)
    with pytest.raises(TransientError) as caught:
        await stage_review(_args(), _ctx(forge))
    assert caught.value is boom
    assert forge.submits == [], "staging must never submit"


async def test_stage_never_submits() -> None:
    forge = _Forge()
    await stage_review(_args(), _ctx(forge))
    assert forge.submits == []


# --------------------------------------------------------------------------- #
# submit_review
# --------------------------------------------------------------------------- #
async def test_submit_without_a_forge_is_a_permanent_error() -> None:
    with pytest.raises(PermanentError) as caught:
        await submit_review(SubmitReviewArgs(review_id="rev_1", body="b"), _ctx(None))
    assert "no forge bound" in str(caught.value)


async def test_submit_hands_the_forge_the_staged_review_by_both_spellings() -> None:
    forge = _Forge()
    await submit_review(
        SubmitReviewArgs(review_id="rev_1", body="Final." + FOOTER, accept_heads=[SHA, SHA]), _ctx(forge)
    )
    ((handle, body, heads),) = forge.submits
    assert (handle.review_id, handle.id, handle.state) == ("rev_1", "rev_1", "PENDING")
    assert (handle.repo, handle.pr) == ("o/r", 42)
    assert body == "Final." + FOOTER
    assert heads == frozenset({SHA}) and isinstance(heads, frozenset)


async def test_submit_without_accept_heads_passes_an_empty_set() -> None:
    forge = _Forge()
    await submit_review(SubmitReviewArgs(review_id="rev_1", body="b"), _ctx(forge))
    assert forge.submits[0][2] == frozenset()


async def test_submit_result_reflects_the_forge_and_echoes_the_count() -> None:
    forge = _Forge(submitted=SimpleNamespace(review_id="rev_1", state="submitted"))
    out = await submit_review(SubmitReviewArgs(review_id="rev_1", body="b", comments=4), _ctx(forge))
    assert out == SubmitReviewResult(review_id="rev_1", state="SUBMITTED", comments=4)


@pytest.mark.parametrize(
    "returned",
    [SimpleNamespace(), SimpleNamespace(review_id="", id="", state=None)],
)
async def test_submit_falls_back_to_the_requested_id_when_the_forge_names_none(returned: Any) -> None:
    out = await submit_review(SubmitReviewArgs(review_id="rev_7", body="b"), _ctx(_Forge(submitted=returned)))
    assert (out.review_id, out.state) == ("rev_7", "SUBMITTED")


async def test_submit_failure_propagates() -> None:
    with pytest.raises(PermanentError):
        await submit_review(
            SubmitReviewArgs(review_id="rev_1", body="b"), _ctx(_Forge(error=PermanentError("github", 422)))
        )


async def test_stage_then_submit_against_the_fixture_forge() -> None:
    """The fixture forge reads `.id` on submit; an `id` of None would look like a missing review."""
    forge = FixtureForge(load_fixture("fx00"))
    ctx = _ctx(forge)
    staged = await stage_review(_args(), ctx)
    assert staged.review_id == "rev_1"
    await submit_review(SubmitReviewArgs(review_id=staged.review_id, body="done"), ctx)
    assert forge.submitted == [{"id": "rev_1", "body": "done"}]
    assert [name for name, _ in forge.calls].count("create_pending_review") == 1


# --------------------------------------------------------------------------- #
# unsafe input is refused by the argument models
# --------------------------------------------------------------------------- #
def _stage(**overrides: Any) -> dict[str, Any]:
    base = {"commit_id": SHA, "summary_md": "s", "comments": [{"path": "a.py", "line": 1, "body": "b"}]}
    return {**base, **overrides}


def test_the_dispatchers_strict_validation_accepts_the_phase_output() -> None:
    parsed = StageReviewArgs.model_validate(_stage(), strict=True)
    assert parsed.comments[0].side == "RIGHT"


@pytest.mark.parametrize(
    "bad",
    [
        {"commit_id": "HEAD"},
        {"commit_id": "A" * 40},
        {"commit_id": "a" * 39},
        {"summary_md": ""},
        {"summary_md": "x" * 60_001},
        {"event": "APPROVE"},
        {"comments": [{"path": "a.py", "line": 0, "body": "b"}]},
        {"comments": [{"path": "", "line": 1, "body": "b"}]},
        {"comments": [{"path": "a.py", "line": 1, "body": ""}]},
        {"comments": [{"path": "a.py", "line": 1, "body": "b", "side": "BOTH"}]},
        {"comments": [{"path": "a.py", "line": 1, "body": "b", "start_line": 1}]},
        {"comments": [{"path": "a.py", "line": 1, "body": "b"}] * 61},
    ],
)
def test_stage_arguments_that_must_be_refused(bad: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        StageReviewArgs.model_validate(_stage(**bad), strict=True)


@pytest.mark.parametrize(
    "bad",
    [
        {"review_id": ""},
        {"review_id": "x" * 65},
        {"body": "x" * 60_001},
        # `event` is part of the schema since 29 Nov so R-REVIEW-EVENT can see it: "APPROVE" is refused by
        # the policy engine and the handler (tests/policy/test_review_event_is_live.py); only a MALFORMED
        # event is the schema's business.
        {"event": ""},
        {"event": "x" * 33},
        {"review_id": 5},
    ],
)
def test_submit_arguments_that_must_be_refused(bad: dict[str, Any]) -> None:
    good = {"review_id": "rev_1", "body": "b"}
    with pytest.raises(ValidationError):
        SubmitReviewArgs.model_validate({**good, **bad}, strict=True)


# --------------------------------------------------------------------------- #
# registration
# --------------------------------------------------------------------------- #
def _registry() -> ToolRegistry:
    registry = ToolRegistry()
    register_review_tools(registry)
    return registry


def test_both_tools_are_registered_as_remote_writes() -> None:
    registry = _registry()
    # discard_review (29 Nov) is the compensation write that makes stage-then-submit reversible.
    assert registry.names() == ["discard_review", "stage_review", "submit_review"]
    for name in registry.names():
        spec = registry.get(name).spec  # type: ignore[union-attr]
        assert spec.capability == "WRITE_REMOTE"
        assert spec.blast == "PR"
        assert spec.idempotent is True
        assert spec.owner_module == "MOD-09"
    assert registry.get("stage_review").spec.effect == "remote_marker"  # type: ignore[union-attr]
    assert registry.get("submit_review").spec.effect == "remote_ref"  # type: ignore[union-attr]
    assert registry.get("discard_review").spec.effect == "remote_ref"  # type: ignore[union-attr]
    assert registry.get("discard_review").spec.reversible is False  # type: ignore[union-attr]


def test_the_handlers_and_models_are_the_ones_in_this_module() -> None:
    registry = _registry()
    stage, submit = registry.get("stage_review"), registry.get("submit_review")
    assert stage.handler is stage_review and submit.handler is submit_review  # type: ignore[union-attr]
    assert stage.spec.input_model is StageReviewArgs  # type: ignore[union-attr]
    assert submit.spec.output_model is SubmitReviewResult  # type: ignore[union-attr]


def test_the_review_tools_are_limited_to_the_writing_phases() -> None:
    """Nothing may post to the forge while gathering, analysing or verifying."""
    assert frozenset({"ACT", "SUMMARIZE"}) == WRITE_PHASES
    registry = _registry()
    for name in registry.names():
        phases = registry.get(name).spec.allowed_phases  # type: ignore[union-attr]
        assert phases == WRITE_PHASES
        assert not phases & {"INIT", "PLAN", "GATHER", "ANALYZE", "VERIFY"}


def test_registering_twice_is_refused_and_a_frozen_registry_is_closed() -> None:
    registry = _registry()
    with pytest.raises(InvariantViolation):
        register_review_tools(registry)
    fresh = ToolRegistry()
    fresh.freeze()
    with pytest.raises(InvariantViolation):
        register_review_tools(fresh)
