"""Idempotency verdict tests (MOD-15 §5.6).

The question this module answers is whether a resumed run may re-run one effect. Getting it wrong posts
the same review twice, which is exactly the failure the whole idempotency story exists to prevent -- and
it is invisible in a normal run, so it needs tests rather than a demo.

The verdicts are ordered by what they permit, and the two easiest to conflate are the interesting ones:
`MAY_RETRY` means the ledger is sure nothing happened, and `MUST_RECONCILE` means nothing is recorded
but something probably did.
"""

from __future__ import annotations

import pytest

from vigil.reliability.idem import RETRYABLE, Decision, Verdict, decide, in_doubt, summarize


def _state(status: str, **kwargs: object) -> object:
    base: dict[str, object] = {
        "status": status,
        "args_digest": "",
        "remote_ref": "",
        "attempts": 0,
        "reason": "",
    }
    base.update(kwargs)
    return type("E", (), base)()


# --------------------------------------------------------------------------- #
# the retryable verdicts
# --------------------------------------------------------------------------- #
def test_no_row_and_no_marker_may_retry() -> None:
    """Nothing was recorded anywhere, so there is nothing to duplicate."""
    d = decide(ledger_state=None)
    assert d.verdict is Verdict.MAY_RETRY
    assert d.may_run is True


def test_a_failed_effect_may_be_retried() -> None:
    d = decide(ledger_state=_state("failed", reason="timeout"))
    assert d.verdict is Verdict.MAY_RETRY_AFTER_FAILURE
    assert d.may_run is True
    assert "timeout" in d.reason


def test_only_the_two_retryable_verdicts_are_in_retryable() -> None:
    assert RETRYABLE == {Verdict.MAY_RETRY, Verdict.MAY_RETRY_AFTER_FAILURE}
    assert Verdict.MUST_RECONCILE not in RETRYABLE
    assert Verdict.ALREADY_DONE not in RETRYABLE
    assert Verdict.CONFLICT not in RETRYABLE


# --------------------------------------------------------------------------- #
# the verdicts that must NEVER run the handler
# --------------------------------------------------------------------------- #
def test_a_done_effect_may_never_run_again() -> None:
    d = decide(ledger_state=_state("done", remote_ref="rev_1"))
    assert d.verdict is Verdict.ALREADY_DONE
    assert d.may_run is False
    assert d.remote_ref == "rev_1", "the existing remote ref must be handed back"


def test_a_pending_effect_must_be_reconciled_and_never_retried() -> None:
    """THE one that matters. `pending` means the write was started and its outcome was never recorded,
    so it may or may not have landed. Retrying here is how a review is posted twice."""
    d = decide(ledger_state=_state("pending"))
    assert d.verdict is Verdict.MUST_RECONCILE
    assert d.may_run is False, "a pending effect must never be blindly retried"
    assert "checked remotely" in d.reason


def test_no_row_but_a_remote_marker_must_be_reconciled() -> None:
    """The local record was lost; the remote effect was not. Running it again would duplicate it."""
    d = decide(ledger_state=None, marker_seen=True, marker_ref="rev_9")
    assert d.verdict is Verdict.MUST_RECONCILE
    assert d.may_run is False
    assert d.remote_ref == "rev_9"


def test_a_done_effect_with_a_different_payload_is_a_conflict() -> None:
    """The key matched but the content did not. Silently overwriting would rewrite history."""
    d = decide(ledger_state=_state("done", args_digest="a" * 16), expected_digest="b" * 16)
    assert d.verdict is Verdict.CONFLICT
    assert d.may_run is False
    assert "different payload" in d.reason


def test_a_done_effect_with_the_same_payload_is_not_a_conflict() -> None:
    d = decide(ledger_state=_state("done", args_digest="a" * 16), expected_digest="a" * 16)
    assert d.verdict is Verdict.ALREADY_DONE


def test_an_unknown_digest_present_does_not_cause_a_conflict() -> None:
    """Not knowing the digest must not be treated as a mismatch, or every resume would conflict."""
    d = decide(ledger_state=_state("done", args_digest="a" * 16))
    assert d.verdict is Verdict.ALREADY_DONE


# --------------------------------------------------------------------------- #
# the precedence, which is what makes the rule safe
# --------------------------------------------------------------------------- #
def test_the_ledger_beats_the_marker() -> None:
    """A `done` row plus a marker is still done: the authoritative source decides first."""
    d = decide(ledger_state=_state("done"), marker_seen=True, marker_ref="rev_1")
    assert d.verdict is Verdict.ALREADY_DONE


def test_a_done_row_beats_a_conflicting_expectation_of_retry() -> None:
    """Even with no marker and a plausible-looking retry, a done row stops it."""
    assert decide(ledger_state=_state("done")).may_run is False


def test_pending_beats_the_absence_of_a_marker() -> None:
    """`pending` is dangerous on its own: the absence of a marker proves nothing, because the crash may
    have happened before the marker could be read."""
    d = decide(ledger_state=_state("pending"), marker_seen=False)
    assert d.verdict is Verdict.MUST_RECONCILE


def test_an_unrecognised_status_is_treated_as_unsafe() -> None:
    """An unknown status must not fall through to 'retry'. Failing safe is the only defensible default
    when the alternative is posting twice."""
    d = decide(ledger_state=_state("something_new"))
    assert d.verdict is Verdict.MUST_RECONCILE, "an unknown ledger status must not be retryable"


# --------------------------------------------------------------------------- #
# the helpers
# --------------------------------------------------------------------------- #
def test_in_doubt_counts_only_pending() -> None:
    """A `done` row is not in doubt and a `failed` row is merely retryable; counting either would make
    the report cry wolf."""
    states = [_state("done"), _state("done"), _state("pending"), _state("failed")]
    doubtful = in_doubt(states)
    assert len(doubtful) == 1
    assert doubtful[0].status == "pending"


def test_summarize_is_sorted_and_counts_every_status() -> None:
    got = summarize([_state("done"), _state("done"), _state("pending"), _state("failed")])
    assert got == {"done": 2, "failed": 1, "pending": 1}
    assert list(got) == sorted(got), "sorted keys keep the trace deterministic"


def test_summarize_handles_an_unknown_status_without_crashing() -> None:
    assert summarize([_state("weird")]) == {"weird": 1}
    assert summarize([]) == {}


def test_a_decision_serialises_with_its_reason() -> None:
    """`why` is what a human audits, so it must survive serialisation."""
    payload = decide(ledger_state=_state("pending")).as_dict()
    assert payload["verdict"] == "must_reconcile"
    assert payload["may_run"] is False
    assert payload["reason"]
    assert isinstance(Decision(Verdict.MAY_RETRY, "x").as_dict(), dict)


@pytest.mark.parametrize(
    ("status", "may_run"),
    [("done", False), ("pending", False), ("failed", True), ("", True)],
)
def test_the_may_run_table(status: str, may_run: bool) -> None:
    """One table, so a future verdict cannot quietly become retryable by accident."""
    assert decide(ledger_state=_state(status)).may_run is may_run
