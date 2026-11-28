"""Unit tests for :mod:`vigil.reliability.breaker`.

``now`` is driven by hand everywhere: no test sleeps, and every transition is asserted at the
exact second it should happen rather than "within a tolerance of a real clock".  The three
transitions are covered in both directions, including the two interesting ones — a HALF_OPEN that
closes only after ``half_open_successes`` and one that reopens on a *single* failure.
"""

from __future__ import annotations

import json
import math

import pytest

from vigil.reliability.breaker import (
    FAILURES_KEY,
    OPENED_AT_KEY,
    SINCE_KEY,
    STATE_KEY,
    BreakerState,
    CircuitBreaker,
)
from vigil.util.canon import canon, canon_str

_REFUSED_MSG = "refused by the breaker"


class Refused(Exception):
    """A stand-in for the retryable error a refused call would raise at the call site."""

    def __init__(self) -> None:
        super().__init__(_REFUSED_MSG)


# --------------------------------------------------------------------------- #
# construction                                                                 #
# --------------------------------------------------------------------------- #
def test_defaults_match_the_module_contract() -> None:
    breaker = CircuitBreaker()
    assert breaker.failure_threshold == 3
    assert breaker.reset_timeout_s == 30.0
    assert breaker.half_open_successes == 2
    assert breaker.state(0.0) is BreakerState.CLOSED
    assert breaker.allow(0.0) is True


@pytest.mark.parametrize(
    "kwargs",
    [
        {"failure_threshold": 0},
        {"failure_threshold": -1},
        {"reset_timeout_s": -0.1},
        {"half_open_successes": 0},
    ],
)
def test_impossible_configuration_is_refused(kwargs: dict[str, float]) -> None:
    with pytest.raises(ValueError):
        CircuitBreaker(**kwargs)  # type: ignore[arg-type]


def test_the_module_state_enum_is_string_valued() -> None:
    assert [s.value for s in BreakerState] == ["closed", "open", "half_open"]


# --------------------------------------------------------------------------- #
# CLOSED -> OPEN                                                               #
# --------------------------------------------------------------------------- #
def test_closed_admits_calls() -> None:
    breaker = CircuitBreaker()
    assert breaker.allow(0.0) is True
    assert breaker.allow(1.0) is True


def test_closed_opens_after_exactly_the_threshold_of_consecutive_failures() -> None:
    breaker = CircuitBreaker(failure_threshold=3)
    for _ in range(2):
        breaker.record_failure(0.0)
    assert breaker.state(0.0) is BreakerState.CLOSED  # below the threshold: still closed

    breaker.record_failure(0.0)
    assert breaker.state(0.0) is BreakerState.OPEN
    assert breaker.allow(0.0) is False


def test_a_success_in_closed_resets_the_consecutive_failure_count() -> None:
    breaker = CircuitBreaker(failure_threshold=3)
    breaker.record_failure(0.0)
    breaker.record_failure(0.0)
    breaker.record_success(0.0)
    breaker.record_failure(0.0)
    breaker.record_failure(0.0)
    assert breaker.state(0.0) is BreakerState.CLOSED  # 2 failures since the success, not 4

    breaker.record_failure(0.0)
    assert breaker.state(0.0) is BreakerState.OPEN


def test_failures_do_not_decay_on_their_own() -> None:
    """Consecutive is about success, not about time: a gap does not clear the count."""
    breaker = CircuitBreaker(failure_threshold=3)
    breaker.record_failure(0.0)
    breaker.record_failure(1000.0)
    breaker.record_failure(2000.0)
    assert breaker.state(2000.0) is BreakerState.OPEN


# --------------------------------------------------------------------------- #
# OPEN -> HALF_OPEN (and OPEN refuses in the meantime)                          #
# --------------------------------------------------------------------------- #
def test_open_refuses_without_any_call_to_the_dependency() -> None:
    breaker = CircuitBreaker(failure_threshold=3, reset_timeout_s=30.0, half_open_successes=2)
    calls = 0

    def call() -> str:
        """Exactly what a caller does: ask the breaker first, then touch the dependency."""
        nonlocal calls
        if not breaker.allow(39.999):
            raise Refused()
        calls += 1
        return "reached the dependency"

    for _ in range(3):
        breaker.record_failure(10.0)
    with pytest.raises(Refused):
        # Ten attempts inside the reset window, and not one of them reaches the dependency.
        for _ in range(10):
            call()
    assert breaker.state(39.999) is BreakerState.OPEN
    assert calls == 0  # the whole point: a dead dependency is not hammered


def test_open_becomes_half_open_only_after_the_reset_timeout_elapsed() -> None:
    breaker = CircuitBreaker(failure_threshold=1, reset_timeout_s=30.0)
    breaker.record_failure(100.0)
    assert breaker.state(100.0) is BreakerState.OPEN
    assert breaker.state(129.999) is BreakerState.OPEN
    assert breaker.allow(129.999) is False
    assert breaker.state(130.0) is BreakerState.HALF_OPEN  # the boundary second counts
    assert breaker.allow(130.0) is True


def test_half_open_admits_only_the_number_of_probes_the_close_rule_needs() -> None:
    breaker = CircuitBreaker(failure_threshold=1, reset_timeout_s=10.0, half_open_successes=2)
    breaker.record_failure(0.0)
    assert breaker.allow(10.0) is True  # probe 1, booked
    assert breaker.allow(10.0) is True  # probe 2, booked
    assert breaker.allow(10.0) is False  # the budget is fully booked until an outcome records
    breaker.record_success(10.0)  # probe 1 came back green: its slot is spent on a win
    assert breaker.allow(10.0) is False  # ...so it does not also free a new probe
    breaker.record_success(10.0)  # probe 2 came back green
    assert breaker.state(10.0) is BreakerState.CLOSED


def test_half_open_ignores_an_outcome_from_a_call_the_breaker_did_not_admit() -> None:
    """A success the breaker never admitted still counts as evidence, and never wedges it open.

    One unpaired success is one unit of evidence toward closing; it must not decrement the
    in-flight count below zero either, which would hand the breaker budget it never handed out.
    """
    breaker = CircuitBreaker(failure_threshold=1, reset_timeout_s=5.0, half_open_successes=2)
    breaker.record_failure(0.0)
    breaker.record_success(5.0)  # never admitted, but the evidence is real
    assert breaker.state(5.0) is BreakerState.HALF_OPEN
    assert breaker.allow(5.0) is True  # room for the second success
    breaker.record_success(5.0)
    assert breaker.state(5.0) is BreakerState.CLOSED


def test_half_open_caps_a_fan_out_at_the_probe_budget() -> None:
    breaker = CircuitBreaker(failure_threshold=1, reset_timeout_s=5.0, half_open_successes=3)
    breaker.record_failure(0.0)
    admitted = [breaker.allow(5.0) for _ in range(10)]
    assert admitted == [True, True, True, False, False, False, False, False, False, False]
    breaker.record_success(5.0)  # one admitted probe answered; its slot is now a win
    assert [breaker.allow(5.0) for _ in range(2)] == [False, False]


def test_a_lost_outcome_keeps_half_open_refusing_until_the_window_restarts() -> None:
    """Pins the documented shortcut: a booked probe with no outcome is not released by time.

    The module has no clock of its own, so a slot cannot age out; this test states the consequence
    plainly rather than letting it be discovered in production.  A failing probe *does* release the
    budget, because the failure path clears both counters and restarts the window.
    """
    breaker = CircuitBreaker(failure_threshold=1, reset_timeout_s=5.0, half_open_successes=2)
    breaker.record_failure(0.0)
    assert breaker.allow(5.0) is True
    assert breaker.allow(5.0) is True
    assert breaker.allow(6.0) is False  # still refusing, even though time kept passing
    assert breaker.allow(10_000.0) is False

    breaker.record_failure(6.0)  # a probe answered, and answered badly: the window restarts
    assert breaker.state(10.0) is BreakerState.OPEN
    assert breaker.state(11.0) is BreakerState.HALF_OPEN
    assert breaker.allow(11.0) is True


# --------------------------------------------------------------------------- #
# HALF_OPEN -> CLOSED                                                          #
# --------------------------------------------------------------------------- #
def test_half_open_closes_after_the_configured_successes_and_not_before() -> None:
    breaker = CircuitBreaker(failure_threshold=3, reset_timeout_s=30.0, half_open_successes=2)
    for _ in range(3):
        breaker.record_failure(0.0)

    assert breaker.allow(30.0) is True
    breaker.record_success(30.0)
    assert breaker.state(30.0) is BreakerState.HALF_OPEN  # one success is not enough

    assert breaker.allow(30.0) is True
    breaker.record_success(30.0)
    assert breaker.state(30.0) is BreakerState.CLOSED
    assert breaker.allow(30.0) is True
    assert breaker.allow(9999.0) is True  # the timer is gone, not merely expired


def test_one_success_is_enough_when_half_open_successes_is_one() -> None:
    breaker = CircuitBreaker(failure_threshold=1, reset_timeout_s=5.0, half_open_successes=1)
    breaker.record_failure(0.0)
    assert breaker.allow(5.0) is True
    breaker.record_success(5.0)
    assert breaker.state(5.0) is BreakerState.CLOSED


# --------------------------------------------------------------------------- #
# HALF_OPEN -> OPEN                                                            #
# --------------------------------------------------------------------------- #
def test_half_open_reopens_on_a_single_failure() -> None:
    breaker = CircuitBreaker(failure_threshold=3, reset_timeout_s=30.0, half_open_successes=5)
    for _ in range(3):
        breaker.record_failure(0.0)
    assert breaker.allow(30.0) is True
    breaker.record_success(30.0)  # four more successes were still required

    breaker.record_failure(30.0)
    assert breaker.state(30.0) is BreakerState.OPEN
    assert breaker.allow(30.0) is False
    # One failure discarded the half-open progress: a new window is required.
    assert breaker.state(59.999) is BreakerState.OPEN
    assert breaker.state(60.0) is BreakerState.HALF_OPEN
    assert breaker.allow(60.0) is True


def test_reopening_restarts_the_timer_from_the_failure_not_the_first_open() -> None:
    breaker = CircuitBreaker(failure_threshold=1, reset_timeout_s=30.0)
    breaker.record_failure(0.0)
    assert breaker.state(29.0) is BreakerState.OPEN
    # Still OPEN when the failed probe lands at 29.0: the window restarts there.
    breaker.record_failure(29.0)
    assert breaker.state(58.999) is BreakerState.OPEN
    assert breaker.state(59.0) is BreakerState.HALF_OPEN


def test_a_failure_recorded_while_open_refreshes_the_window() -> None:
    breaker = CircuitBreaker(failure_threshold=1, reset_timeout_s=10.0)
    breaker.record_failure(0.0)
    breaker.record_failure(5.0)  # e.g. a call admitted before the breaker opened
    assert breaker.state(14.999) is BreakerState.OPEN
    assert breaker.state(15.0) is BreakerState.HALF_OPEN


def test_a_success_reported_while_open_does_not_close_the_breaker() -> None:
    """A call the breaker refused cannot have succeeded: only a probe may close it."""
    breaker = CircuitBreaker(failure_threshold=1, reset_timeout_s=10.0)
    breaker.record_failure(0.0)
    breaker.record_success(1.0)
    assert breaker.state(1.0) is BreakerState.OPEN
    assert breaker.allow(1.0) is False
    assert breaker.state(10.0) is BreakerState.HALF_OPEN


# --------------------------------------------------------------------------- #
# snapshot                                                                     #
# --------------------------------------------------------------------------- #
def test_snapshot_reports_the_state_counters_and_age() -> None:
    breaker = CircuitBreaker(failure_threshold=3, reset_timeout_s=30.0)
    fresh = breaker.snapshot(0.0)
    assert fresh == {STATE_KEY: "closed", FAILURES_KEY: 0, SINCE_KEY: None, OPENED_AT_KEY: None}

    breaker.record_failure(10.0)
    breaker.record_failure(10.0)
    two = breaker.snapshot(12.5)
    assert two[STATE_KEY] == "closed"
    assert two[FAILURES_KEY] == 2
    assert two[SINCE_KEY] is None

    breaker.record_failure(10.0)
    opened = breaker.snapshot(12.5)
    assert opened[STATE_KEY] == "open"
    assert opened[FAILURES_KEY] == 0  # the counter is spent when the outage starts
    assert opened[OPENED_AT_KEY] == 10.0
    assert opened[SINCE_KEY] == 2.5
    assert breaker.snapshot(40.0)[SINCE_KEY] == 30.0
    assert breaker.snapshot(40.0)[STATE_KEY] == "half_open"


def test_snapshot_works_with_no_argument() -> None:
    breaker = CircuitBreaker()
    payload = breaker.snapshot()
    assert payload[STATE_KEY] == "closed"
    assert payload[SINCE_KEY] is None


def test_snapshot_is_json_safe_and_canonicalisable() -> None:
    breaker = CircuitBreaker(failure_threshold=1, reset_timeout_s=30.0)
    breaker.record_failure(0.0)
    payload = breaker.snapshot(12.5)
    # json.dumps with allow_nan=False is the same refusal the canonical profile makes.
    assert json.loads(json.dumps(payload, allow_nan=False)) == payload
    assert isinstance(payload[STATE_KEY], str) and not isinstance(payload[STATE_KEY], BreakerState)
    assert canon_str(payload)  # no CanonError, and a stable string
    assert canon(payload) == canon(breaker.snapshot(12.5))  # same now -> same bytes
    for key, value in payload.items():
        assert isinstance(key, str)
        if isinstance(value, float):
            assert math.isfinite(value)


def test_snapshot_never_confuses_a_negative_age_with_a_real_one() -> None:
    """A clock that appears to go backwards is clamped to zero rather than reported as negative."""
    breaker = CircuitBreaker(failure_threshold=1, reset_timeout_s=10.0)
    breaker.record_failure(100.0)
    assert breaker.snapshot(99.0)[SINCE_KEY] == 0.0


def test_snapshot_does_not_mutate_the_breaker() -> None:
    breaker = CircuitBreaker(failure_threshold=1, reset_timeout_s=10.0)
    breaker.record_failure(0.0)
    before = breaker.snapshot(10.0)
    breaker.snapshot(10.0)
    breaker.snapshot(10.0)
    assert breaker.snapshot(10.0) == before


def test_state_does_not_mutate_but_allow_does() -> None:
    closed = CircuitBreaker()
    assert [closed.state(0.0) for _ in range(3)] == [BreakerState.CLOSED] * 3
    for _ in range(5):
        closed.allow(0.0)
    assert closed.snapshot(0.0)[FAILURES_KEY] == 0

    breaker = CircuitBreaker(failure_threshold=1, reset_timeout_s=10.0, half_open_successes=2)
    breaker.record_failure(0.0)
    # Reading state a hundred times changes nothing, including the probe budget.
    assert [breaker.state(10.0) for _ in range(100)] == [BreakerState.HALF_OPEN] * 100
    assert [breaker.allow(10.0) for _ in range(3)] == [True, True, False]
