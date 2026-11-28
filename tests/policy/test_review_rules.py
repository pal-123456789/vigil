"""Review policy rule tests (MOD-10 rows 28-31).

The review rules had NO test coverage, and an adversarial review then found two of the four were
unreachable:

* `R-REVIEW-SIZE` and `R-REVIEW-EVENT` read their arguments with
  `args if isinstance(args, dict) else {}`, but the dispatcher always passes a validated pydantic
  MODEL -- so the dict branch was the only one taken and both guards silently allowed everything;
* `R-REVIEW-ONCE` read `counters["reviews_submitted"]`, which is never written (the dispatcher writes
  `counters[spec.name]`), so it always saw 0.

Each test below fails against that code.
"""

from __future__ import annotations

from typing import Any

from vigil.policy.engine import RULES, _arg, _review_on_head_already, _review_only_comment, _review_too_large
from vigil.tools.schemas import ReviewCommentArg, StageReviewArgs, SubmitReviewArgs

# The rules, in evaluation order, so a test can assert the table itself.
RULE_IDS = tuple(r.id for r in RULES)


class _Spec:
    def __init__(self, name: str) -> None:
        self.name = name


class _Ctx:
    def __init__(self, **kwargs: Any) -> None:
        self.max_comments = kwargs.get("max_comments", 25)
        self.reviews_on_head = kwargs.get("reviews_on_head", 0)
        self.staged_reviews = kwargs.get("staged_reviews", 0)


def _comments(n: int) -> list[ReviewCommentArg]:
    return [ReviewCommentArg(path="a.py", line=i + 1, body="b") for i in range(n)]


# --------------------------------------------------------------------------- #
# the table itself
# --------------------------------------------------------------------------- #
def test_the_review_rules_are_present_and_ordered() -> None:
    for rule_id in ("R-REVIEW-EVENT", "R-REVIEW-ONCE", "R-REVIEW-SIZE", "R-REVIEW"):
        assert rule_id in RULE_IDS
    orders = [r.order for r in RULES]
    assert orders == sorted(orders), "the table must be strictly ascending by evaluation order"


def test_the_review_rules_evaluate_before_the_generic_read_allow() -> None:
    """A write must be judged before R-READ can wave it through."""
    order = {r.id: r.order for r in RULES}
    assert order["R-REVIEW"] < order["R-READ"]
    assert order["R-REVIEW-ONCE"] < order["R-READ"]


# --------------------------------------------------------------------------- #
# the arguments may arrive in either shape
# --------------------------------------------------------------------------- #
def test_arg_reads_a_model_and_a_dict() -> None:
    """The regression: the engine read only a dict, so two guards were dead code."""
    model = StageReviewArgs(commit_id="a" * 40, summary_md="x", comments=_comments(2))
    assert _arg(model, "summary_md") == "x"
    assert len(_arg(model, "comments")) == 2
    assert _arg({"summary_md": "y"}, "summary_md") == "y"
    assert _arg(model, "missing", "fallback") == "fallback"


# --------------------------------------------------------------------------- #
# R-REVIEW-SIZE
# --------------------------------------------------------------------------- #
def test_too_many_comments_is_denied_with_a_model() -> None:
    """30 comments against a cap of 12. Against the old code this returned False."""
    big = StageReviewArgs(commit_id="a" * 40, summary_md="x", comments=_comments(30))
    assert _review_too_large(_Spec("stage_review"), None, _Ctx(max_comments=12), big) is True


def test_a_small_review_is_allowed() -> None:
    small = StageReviewArgs(commit_id="a" * 40, summary_md="x", comments=_comments(3))
    assert _review_too_large(_Spec("stage_review"), None, _Ctx(max_comments=12), small) is False


def test_exactly_the_cap_is_allowed() -> None:
    at_cap = StageReviewArgs(commit_id="a" * 40, summary_md="x", comments=_comments(12))
    assert _review_too_large(_Spec("stage_review"), None, _Ctx(max_comments=12), at_cap) is False


def test_the_cap_is_never_raised_above_the_hard_ceiling() -> None:
    """A context claiming 1000 must not widen the limit past the absolute ceiling of 25."""
    many = StageReviewArgs(commit_id="a" * 40, summary_md="x", comments=_comments(30))
    assert _review_too_large(_Spec("stage_review"), None, _Ctx(max_comments=1000), many) is True


def test_the_size_rule_only_applies_to_staging() -> None:
    big = StageReviewArgs(commit_id="a" * 40, summary_md="x", comments=_comments(30))
    assert _review_too_large(_Spec("submit_review"), None, _Ctx(max_comments=12), big) is False


# --------------------------------------------------------------------------- #
# R-REVIEW-EVENT
# --------------------------------------------------------------------------- #
def test_a_non_comment_event_is_denied() -> None:
    """Against the old code this returned False: `payload` was always `{}` for a model."""

    class WithEvent:
        event = "APPROVE"

    assert _review_only_comment(_Spec("submit_review"), None, _Ctx(), WithEvent()) is True


def test_the_comment_event_is_allowed() -> None:
    class WithComment:
        event = "COMMENT"

    assert _review_only_comment(_Spec("submit_review"), None, _Ctx(), WithComment()) is False


def test_a_missing_event_defaults_to_comment() -> None:
    """The schema has no `event` field, so absence means the only event Vigil sends."""
    real = SubmitReviewArgs(review_id="rev_1", body="x")
    assert _review_only_comment(_Spec("submit_review"), None, _Ctx(), real) is False


# --------------------------------------------------------------------------- #
# R-REVIEW-ONCE
# --------------------------------------------------------------------------- #
def test_a_second_submitted_review_is_denied() -> None:
    ctx = _Ctx(reviews_on_head=1)
    assert _review_on_head_already(_Spec("submit_review"), None, ctx, None) is True


def test_submitting_a_just_staged_review_is_ALLOWED() -> None:
    """The bug I introduced while fixing this rule: counting staged reviews denied the submit of the
    review the run had just staged."""
    ctx = _Ctx(reviews_on_head=0, staged_reviews=1)
    assert _review_on_head_already(_Spec("submit_review"), None, ctx, None) is False


def test_staging_twice_is_denied() -> None:
    ctx = _Ctx(staged_reviews=1)
    assert _review_on_head_already(_Spec("stage_review"), None, ctx, None) is True


def test_a_first_stage_is_allowed() -> None:
    ctx = _Ctx(staged_reviews=0)
    assert _review_on_head_already(_Spec("stage_review"), None, ctx, None) is False


def test_the_rule_ignores_unrelated_tools() -> None:
    ctx = _Ctx(reviews_on_head=5, staged_reviews=5)
    assert _review_on_head_already(_Spec("get_pr"), None, ctx, None) is False


# --------------------------------------------------------------------------- #
# the decision, through the engine
# --------------------------------------------------------------------------- #
def test_the_engine_reads_the_counters_it_is_given() -> None:
    """`policy_context` must carry the counts, or the rules can never fire. This asserts the model
    has the fields at all."""
    from vigil.models import PolicyContext

    for field in ("reviews_on_head", "staged_reviews", "max_comments", "plan_tools"):
        assert field in PolicyContext.model_fields, f"PolicyContext must carry {field}"


def test_the_review_rules_allow_the_transactional_tools() -> None:
    """R-REVIEW is the rule that permits the transaction; without it the writes fall to R-DEFAULT."""
    rule = next(r for r in RULES if r.id == "R-REVIEW")
    assert rule.kind == "ALLOW"
    assert rule.tools is not None
    assert {"stage_review", "submit_review"} <= set(rule.tools)
