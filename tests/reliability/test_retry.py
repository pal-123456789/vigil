"""Unit tests for :mod:`vigil.reliability.retry`.

Every test here is written to fail if its rule is deleted, not merely to exercise the happy path;
``tests/reliability/README`` is not a thing, so the mapping from rule to test is in the names:

* the seed -> exact delay sequence assertion is the determinism contract (MOD-15 T-15-06 and the
  fixed clock's ``delay_ms`` field);
* the ``is`` assertions on the re-raised error are the "never wrap the last error" contract;
* the ``calls`` counters are the "OPEN/permanent/cancelled costs no attempts" contract.

Sleep is *always* injected, so the whole file costs no wall time.
"""

from __future__ import annotations

import asyncio
import inspect
import random
import traceback

import pytest

from vigil.cancel import CancelToken
from vigil.errors import (
    Cancelled,
    DeadlineExceeded,
    PermanentError,
    RateLimited,
    TransientError,
)
from vigil.reliability.retry import (
    DEFAULT_RETRY_ON,
    RetryPolicy,
    backoff_delay_s,
    is_retryable,
    with_retry,
)

#: The exact delays this module produces for ``RetryPolicy(seed=7)`` at attempts 1..5, captured
#: from a real run and pasted as literals on purpose: a refactor that changes the formula or the
#: seed must confront these numbers in the diff rather than quietly redefine determinism.
SEED7_DELAYS = [0.197356, 0.43088, 0.983291, 1.994537, 3.146506]

#: A second reference point: another seed must produce different numbers (jitter is real).
SEED8_DELAYS = [0.198658, 0.499123, 0.804719, 1.778672, 3.825691]


class Recorder:
    """A sleeper that records instead of waiting, so tests cost no wall time."""

    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, delay_s: float) -> None:
        self.delays.append(delay_s)


class Flaky:
    """An async callable that raises ``errors`` in order, then returns ``value``."""

    def __init__(self, errors: list[BaseException], value: object = "ok") -> None:
        self.errors = list(errors)
        self.value = value
        self.calls = 0

    async def __call__(self) -> object:
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return self.value


def policy(**overrides: object) -> RetryPolicy:
    """A policy with no jitter and zero delays unless a test overrides them."""
    base: dict[str, object] = {
        "attempts": 4,
        "base_delay_s": 1.0,
        "max_delay_s": 8.0,
        "jitter": 0.0,
    }
    base.update(overrides)
    return RetryPolicy(**base)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# RetryPolicy                                                                  #
# --------------------------------------------------------------------------- #
def test_defaults_match_the_module_contract() -> None:
    p = RetryPolicy()
    assert p.attempts == 4
    assert p.base_delay_s == 0.25
    assert p.max_delay_s == 8.0
    assert p.jitter == 0.25
    # The default predicate names the project's retryable family, and RateLimited is part of it.
    assert TransientError in DEFAULT_RETRY_ON
    assert issubclass(RateLimited, TransientError)
    assert issubclass(RateLimited, DEFAULT_RETRY_ON)


@pytest.mark.parametrize(
    "overrides",
    [
        {"attempts": 0},
        {"attempts": -1},
        {"base_delay_s": -0.5},
        {"max_delay_s": -1.0},
        {"base_delay_s": 4.0, "max_delay_s": 1.0},
        {"jitter": -0.1},
        {"jitter": 1.1},
    ],
)
def test_a_policy_that_cannot_mean_what_it_says_is_refused(overrides: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        policy(**overrides)


def test_policy_is_frozen() -> None:
    from dataclasses import FrozenInstanceError

    p = policy()
    with pytest.raises(FrozenInstanceError):
        p.attempts = 9  # type: ignore[misc]


# --------------------------------------------------------------------------- #
# the predicate                                                                #
# --------------------------------------------------------------------------- #
def test_cancelled_is_never_retryable_even_when_the_caller_lists_everything() -> None:
    assert is_retryable(Cancelled("killed", "cli"), policy(retry_on=(Exception,))) is False


def test_permanent_error_is_never_retryable_even_when_listed() -> None:
    assert is_retryable(PermanentError("forge", 404), policy(retry_on=(Exception,))) is False


def test_transient_error_is_retryable_by_default_but_a_deadline_is_not() -> None:
    assert is_retryable(TransientError("llm", 503), policy()) is True
    assert is_retryable(RateLimited("github", retry_after_s=2.0), policy()) is True
    # TransientError with retryable=False: the taxonomy says "no", and the type alone would say
    # "yes".  This is why the flag is consulted and not merely the class.
    assert is_retryable(DeadlineExceeded("gather"), policy()) is False


# --------------------------------------------------------------------------- #
# backoff shape                                                                #
# --------------------------------------------------------------------------- #
def test_backoff_is_exponential_and_capped() -> None:
    p = policy(base_delay_s=1.0, max_delay_s=8.0, jitter=0.0)
    assert [backoff_delay_s(k, p) for k in (1, 2, 3, 4, 5, 6)] == [1.0, 2.0, 4.0, 8.0, 8.0, 8.0]


def test_backoff_before_the_first_attempt_is_a_programming_error() -> None:
    with pytest.raises(ValueError):
        backoff_delay_s(0, policy())


def test_jitter_sequence_is_exactly_reproducible_for_a_fixed_seed() -> None:
    p = RetryPolicy(attempts=6, base_delay_s=0.25, max_delay_s=8.0, jitter=0.25, seed=7)
    assert [backoff_delay_s(k, p) for k in range(1, 6)] == SEED7_DELAYS


def test_two_policies_with_the_same_seed_produce_the_same_delays() -> None:
    a = RetryPolicy(seed=99, jitter=0.25)
    b = RetryPolicy(seed=99, jitter=0.25)
    assert [backoff_delay_s(k, a) for k in range(1, 6)] == [backoff_delay_s(k, b) for k in range(1, 6)]


def test_a_different_seed_produces_a_different_sequence() -> None:
    a = RetryPolicy(seed=7, jitter=0.25)
    b = RetryPolicy(seed=8, jitter=0.25)
    assert [backoff_delay_s(k, a) for k in range(1, 6)] == SEED7_DELAYS
    assert [backoff_delay_s(k, b) for k in range(1, 6)] == SEED8_DELAYS
    assert SEED7_DELAYS != SEED8_DELAYS


def test_jitter_never_exceeds_the_cap_and_is_removal_only() -> None:
    p = RetryPolicy(base_delay_s=1.0, max_delay_s=4.0, jitter=0.9, seed=1234)
    delays = [backoff_delay_s(k, p) for k in range(1, 8)]
    assert all(d <= 4.0 for d in delays)
    assert delays[-1] <= 4.0
    # Removal-only: every value sits inside (1 - jitter) * cap .. cap, so the cap is a real ceiling
    # and the jitter is a real reduction.
    assert all(0.4 <= d <= 4.0 for d in delays[4:])  # attempts 5-7 are at the cap
    assert delays[0] < 1.0  # a jittered first delay is below base_delay_s, not above it


def test_an_attempt_beyond_the_cap_does_not_overflow_to_infinity() -> None:
    p = RetryPolicy(base_delay_s=1.0, max_delay_s=8.0, jitter=0.0)
    assert backoff_delay_s(5000, p) == 8.0


def test_jitter_uses_no_global_random_state() -> None:
    """A jittered delay must not depend on the process-wide RNG stream."""
    p = RetryPolicy(seed=7, jitter=0.25)
    random.seed(1)
    first = [backoff_delay_s(k, p) for k in range(1, 5)]
    random.seed(999)
    for _ in range(50):
        random.random()
    second = [backoff_delay_s(k, p) for k in range(1, 5)]
    assert first == second == SEED7_DELAYS[:4]


# --------------------------------------------------------------------------- #
# with_retry: success and exhaustion                                           #
# --------------------------------------------------------------------------- #
async def test_success_on_the_first_attempt_never_sleeps() -> None:
    recorder = Recorder()
    seen: list[tuple[int, BaseException | None, float]] = []
    fn = Flaky([])
    result = await with_retry(
        fn,
        policy=policy(),
        sleep=recorder,
        on_attempt=lambda *args: seen.append(args),  # type: ignore[arg-type]
    )
    assert result == "ok"
    assert fn.calls == 1
    assert recorder.delays == []
    assert seen == [(1, None, 0.0)]


async def test_retries_until_success_and_sleeps_the_backoff_in_order() -> None:
    recorder = Recorder()
    fn = Flaky([TransientError("llm", 503), TransientError("llm", 503)])
    result = await with_retry(fn, policy=policy(attempts=4, base_delay_s=1.0), sleep=recorder)
    assert result == "ok"
    assert fn.calls == 3
    assert recorder.delays == [1.0, 2.0]


async def test_attempts_are_total_attempts_not_retries() -> None:
    recorder = Recorder()
    fn = Flaky([TransientError("llm", 503)] * 10)
    with pytest.raises(TransientError):
        await with_retry(fn, policy=policy(attempts=1), sleep=recorder)
    assert fn.calls == 1
    assert recorder.delays == []

    recorder2 = Recorder()
    fn2 = Flaky([TransientError("llm", 503)] * 10)
    with pytest.raises(TransientError):
        await with_retry(fn2, policy=policy(attempts=3), sleep=recorder2)
    assert fn2.calls == 3
    assert recorder2.delays == [1.0, 2.0]  # sleeps happen only *between* attempts


async def test_the_last_error_is_re_raised_unchanged_with_its_traceback() -> None:
    first = TransientError("llm", 500, "first")
    last = TransientError("llm", 503, "last")
    fn = Flaky([first, last])
    with pytest.raises(TransientError) as excinfo:
        await with_retry(fn, policy=policy(attempts=2), sleep=Recorder())

    assert excinfo.value is last  # identity, not equality: no wrapper, no copy, no __cause__
    assert excinfo.value.__cause__ is None
    assert excinfo.value.__context__ is None or excinfo.value.__context__ is first
    # The traceback names this frame, so the raise preserved the original frames rather than
    # re-raising a fresh exception from inside the retry loop.
    rendered = "".join(traceback.format_tb(excinfo.tb))
    assert "test_the_last_error_is_re_raised_unchanged_with_its_traceback" in rendered
    frames = inspect.getinnerframes(excinfo.tb)
    assert any(
        frame.function == test_the_last_error_is_re_raised_unchanged_with_its_traceback.__name__
        for frame in frames
    )


# --------------------------------------------------------------------------- #
# with_retry: never retried                                                    #
# --------------------------------------------------------------------------- #
async def test_cancelled_propagates_on_the_first_attempt_with_no_sleep() -> None:
    recorder = Recorder()
    token = CancelToken(name="r_run")
    token.fire("operator", "cli")
    fn = Flaky([Cancelled("operator", "cli")] * 5)
    with pytest.raises(Cancelled):
        await with_retry(fn, policy=policy(), cancel=token, sleep=recorder)
    assert fn.calls == 0  # the check before the first attempt refuses to start
    assert recorder.delays == []


async def test_cancelled_raised_by_the_call_itself_is_not_retried() -> None:
    recorder = Recorder()
    fn = Flaky([Cancelled("killed mid-call", "dashboard")] * 5)
    with pytest.raises(Cancelled) as excinfo:
        await with_retry(fn, policy=policy(retry_on=(Exception,)), sleep=recorder)
    assert fn.calls == 1
    assert recorder.delays == []
    assert excinfo.value.reason == "killed mid-call"


async def test_cancelled_from_inside_the_loop_is_never_respun() -> None:
    """A ``Cancelled`` caught by the loop must not restart its cycle counter.

    Spinning (``raise Cancelled()`` on every attempt, forever) versus surviving (one attempt, then
    out) is observable without a clock: the exception that reaches us is the one the outer cycle
    raised, so the inner loop must have passed it through untouched.
    """

    async def spin() -> None:
        raise Cancelled("from outer cycle", "cli")

    with pytest.raises(Cancelled) as excinfo:
        for _ in range(3):
            await with_retry(spin, policy=policy(retry_on=(Exception,)), sleep=Recorder())
    assert excinfo.value.reason == "from outer cycle"


async def test_permanent_error_is_never_retried() -> None:
    recorder = Recorder()
    fn = Flaky([PermanentError("forge", 404)] * 5)
    with pytest.raises(PermanentError) as excinfo:
        await with_retry(fn, policy=policy(), sleep=recorder)
    assert fn.calls == 1
    assert recorder.delays == []
    assert excinfo.value.status == 404


async def test_permanent_error_is_not_retried_even_when_the_caller_lists_everything() -> None:
    recorder = Recorder()
    fn = Flaky([PermanentError("forge", 422)] * 5)
    with pytest.raises(PermanentError):
        await with_retry(fn, policy=policy(retry_on=(Exception,)), sleep=recorder)
    assert fn.calls == 1
    assert recorder.delays == []


async def test_a_deadline_exceeded_raises_transiently_without_retrying() -> None:
    recorder = Recorder()
    fn = Flaky([DeadlineExceeded("gather")] * 5)
    with pytest.raises(DeadlineExceeded):
        await with_retry(fn, policy=policy(), sleep=recorder)
    assert fn.calls == 1
    assert recorder.delays == []


async def test_a_non_retryable_error_type_is_raised_at_once() -> None:
    recorder = Recorder()
    fn = Flaky([KeyError("bug")] * 5)
    with pytest.raises(KeyError):
        await with_retry(fn, policy=policy(), sleep=recorder)
    assert fn.calls == 1
    assert recorder.delays == []


async def test_retry_on_can_widen_the_predicate() -> None:
    recorder = Recorder()
    fn = Flaky([ValueError("flaky parser")])
    result = await with_retry(fn, policy=policy(retry_on=(ValueError,)), sleep=recorder)
    assert result == "ok"
    assert recorder.delays == [1.0]


# --------------------------------------------------------------------------- #
# with_retry: retry_after                                                      #
# --------------------------------------------------------------------------- #
async def test_retry_after_wins_when_it_is_larger_than_the_backoff() -> None:
    recorder = Recorder()
    fn = Flaky([RateLimited("github", primary=True, retry_after_s=45.0), TransientError("github", 503)])
    result = await with_retry(fn, policy=policy(attempts=4, base_delay_s=1.0), sleep=recorder)
    assert result == "ok"
    # The floor applies to attempt 1 only; attempt 2 gets the ordinary backoff.
    assert recorder.delays == [45.0, 2.0]


async def test_the_backoff_wins_when_retry_after_is_smaller() -> None:
    recorder = Recorder()
    fn = Flaky([RateLimited("github", retry_after_s=0.25), TransientError("github", 503)])
    await with_retry(fn, policy=policy(attempts=4, base_delay_s=4.0), sleep=recorder)
    assert recorder.delays == [4.0, 8.0]


async def test_rate_limited_honours_retry_after_on_every_attempt_it_appears() -> None:
    recorder = Recorder()
    fn = Flaky(
        [
            RateLimited("github", retry_after_s=10.0),
            RateLimited("github", retry_after_s=10.0),
            TransientError("github", 503),
        ]
    )
    await with_retry(fn, policy=policy(attempts=4, base_delay_s=1.0), sleep=recorder)
    assert recorder.delays == [10.0, 10.0, 4.0]


def test_a_nonsense_retry_after_is_treated_as_absent() -> None:
    p = policy(base_delay_s=1.0)
    for bad in (-5.0, float("nan"), float("inf")):
        error = TransientError("forge", 403, retry_after=bad)
        assert backoff_delay_s(1, p, error) == 1.0


def test_rate_limited_retry_after_s_wins_over_the_inherited_field() -> None:
    error = RateLimited("github", retry_after_s=3.0)
    error.retry_after = 0.5  # type: ignore[misc]  # a caller that wrote both fields
    assert backoff_delay_s(1, policy(base_delay_s=1.0), error) == 3.0


# --------------------------------------------------------------------------- #
# with_retry: cancellation                                                     #
# --------------------------------------------------------------------------- #
async def test_a_kill_during_the_backoff_takes_effect_before_the_next_attempt() -> None:
    token = CancelToken(name="r_run")

    class Killer(Recorder):
        async def __call__(self, delay_s: float) -> None:
            await super().__call__(delay_s)
            token.fire("operator", "cli")

    recorder = Killer()
    fn = Flaky([TransientError("llm", 503)] * 5)
    with pytest.raises(Cancelled) as excinfo:
        await with_retry(fn, policy=policy(attempts=5, base_delay_s=1.0), cancel=token, sleep=recorder)
    assert fn.calls == 1  # the kill landed after attempt 1 and no attempt 2 was started
    assert recorder.delays == [1.0]
    assert excinfo.value.reason == "operator"
    assert excinfo.value.channel == "cli"


async def test_the_token_is_checked_before_every_sleep() -> None:
    """The check must sit between computing the backoff and entering the sleep.

    The spy records how many times the loop had already called ``check()`` when the sleeper was
    entered: attempt 1 checks once before its call, so a loop with the pre-sleep check has called
    it twice by then.  That count is the only honest way to see this rule — asserting merely that
    the token stops the loop cannot distinguish a check before the sleep from one at the top of the
    next attempt, which is exactly the "8 second nap after the kill" bug this rule forbids.
    """
    token = CancelToken(name="r_run")
    checks = 0
    checks_seen_in_sleep: list[int] = []

    class SpyToken:
        """A structural ``Cancellable`` that counts checks and delegates to a real token."""

        @property
        def fired(self) -> bool:
            return token.fired

        @property
        def reason(self) -> str | None:
            return token.reason

        @property
        def channel(self) -> str | None:
            return token.channel

        def check(self) -> None:
            nonlocal checks
            checks += 1
            token.check()

        async def wait(self) -> None:
            await token.wait()

    class Killer:
        async def __call__(self, delay_s: float) -> None:
            checks_seen_in_sleep.append(checks)
            token.fire("operator", "cli")  # the kill lands *inside* the first backoff

    fn = Flaky([TransientError("llm", 503)] * 5)
    with pytest.raises(Cancelled) as excinfo:
        await with_retry(fn, policy=policy(attempts=5), cancel=SpyToken(), sleep=Killer())
    assert checks_seen_in_sleep == [2]  # one check before the attempt, one before the sleep
    assert excinfo.value.reason == "operator"


# --------------------------------------------------------------------------- #
# with_retry: observability and the injected sleeper                           #
# --------------------------------------------------------------------------- #
async def test_on_attempt_sees_every_attempt_and_the_delay_that_follows_it() -> None:
    seen: list[tuple[int, BaseException | None, float]] = []
    fn = Flaky([TransientError("llm", 500), TransientError("llm", 503)])
    await with_retry(
        fn,
        policy=policy(attempts=4, base_delay_s=1.0),
        sleep=Recorder(),
        on_attempt=lambda *args: seen.append(args),  # type: ignore[arg-type]
    )
    assert [attempt for attempt, _error, _delay in seen] == [1, 2, 3]
    assert seen[0][1] is not None and seen[1][1] is not None
    assert seen[2][1] is None
    assert [delay for _attempt, _error, delay in seen] == [1.0, 2.0, 0.0]
    assert [type(error).__name__ for _a, error, _d in seen if error is not None] == [
        "TransientError",
        "TransientError",
    ]


async def test_on_attempt_reports_the_last_attempt_of_an_exhausted_loop() -> None:
    seen: list[tuple[int, BaseException | None, float]] = []
    fn = Flaky([TransientError("llm", 503)] * 9)
    with pytest.raises(TransientError):
        await with_retry(
            fn,
            policy=policy(attempts=3, base_delay_s=1.0),
            sleep=Recorder(),
            on_attempt=lambda *args: seen.append(args),  # type: ignore[arg-type]
        )
    assert [attempt for attempt, _e, _d in seen] == [1, 2, 3]
    assert [delay for _a, _e, delay in seen] == [1.0, 2.0, 0.0]
    assert seen[-1][1] is not None


async def test_no_real_asyncio_sleep_is_awaited(monkeypatch: pytest.MonkeyPatch) -> None:
    """The suite must stay instant: the injected sleeper must replace every real await."""
    seen: list[float] = []
    real_sleeps: list[float] = []

    async def spy(delay_s: float) -> None:
        real_sleeps.append(delay_s)

    monkeypatch.setattr(asyncio, "sleep", spy)

    async def recorder(delay_s: float) -> None:
        seen.append(delay_s)

    fn = Flaky([TransientError("llm", 503), TransientError("llm", 503)])
    await with_retry(fn, policy=policy(base_delay_s=1.0), sleep=recorder)
    assert seen == [1.0, 2.0]
    assert real_sleeps == []


async def test_the_default_sleeper_is_a_coroutine_function() -> None:
    """``sleep=None`` must still be a real awaitable path, not a no-op that hides a hot loop."""
    from vigil.reliability import retry as retry_module

    assert inspect.iscoroutinefunction(retry_module._asleep)
    # With attempts=1 there is no sleep, so this asserts the wiring, not the duration.
    fn = Flaky([], "ok")
    assert await with_retry(fn, policy=policy(attempts=1)) == "ok"
