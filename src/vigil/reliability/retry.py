"""Retrying a call that failed for a reason that might pass later.

This is the one place in Vigil that decides *whether* a failure deserves another attempt, and it
is deliberately the only place: a retry loop written inline in a transport is a retry loop nobody
can audit, and the claim that no loop is unbounded is only checkable if every loop is here.

Four rules shape the code, and each one has a test in ``tests/reliability/test_retry.py``:

* :class:`~vigil.errors.Cancelled` is never retried.  A kill that races a provider timeout must
  halt the run, not be smoothed over by the backoff the kill was trying to interrupt.
* :class:`~vigil.errors.PermanentError` is never retried.  Retrying a 404 or a refused request
  burns the wall-clock budget the run needs for the work that could still succeed, and it buries
  the cause under retries that fixed nothing.
* A :class:`~vigil.errors.RateLimited` error's ``retry_after`` is a floor the backoff must clear,
  never a value the backoff may undercut: arriving back early is what turns a limit into a ban.
* The delay sequence is a pure function of ``(policy, attempt, error)``.  Nothing here reads a
  clock or a global RNG, so two runs of the same inputs sleep the same amounts — the property the
  fixed clock depends on (``clock.FIXED_CLOCK_ZEROED_TIMING_EXTRA`` names ``delay_ms`` as a field
  that must be reproducible enough to zero out).

Layering (AGENT.md §2): L1.  It imports stdlib, :mod:`vigil.errors` (L0) and
:mod:`vigil.util.aio` (L0) — the structural :class:`~vigil.util.aio.Cancellable` protocol rather
than ``vigil.cancel.CancelToken``, so the retry loop never depends on the concrete kill-switch
implementation and a test double races identically.
"""

from __future__ import annotations

import asyncio
import hashlib
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Final

from vigil.errors import Cancelled, PermanentError, RateLimited, TransientError
from vigil.util.aio import Cancellable

__all__ = [
    "DEFAULT_RETRY_ON",
    "AttemptHook",
    "RetryPolicy",
    "backoff_delay_s",
    "is_retryable",
    "with_retry",
]

#: Called after every attempt: ``(1-based attempt, error or None, delay_s that follows)``.
#: A ``delay_s`` of ``0.0`` means "no further attempt" — the hook never promises a retry that does
#: not happen, because a trace showing a delay for an attempt that never came is a lie.
AttemptHook = Callable[[int, BaseException | None, float], None]

#: The default retry predicate's types: the project's one retryable family.  ``RateLimited`` is
#: listed for documentation only — it subclasses ``TransientError``, so the tuple names one set.
DEFAULT_RETRY_ON: Final[tuple[type[BaseException], ...]] = (TransientError, RateLimited)

#: First attempt index.  Delays are indexed by the attempt they *follow*, so the delay after
#: attempt ``k`` is ``base * 2 ** (k - 1)`` and attempt 1 never sleeps.
_FIRST_ATTEMPT: Final = 1

_DELAY_DP: Final = 6


async def _asleep(delay_s: float) -> None:
    """The default sleeper: the run's real backoff.  Injected away in tests to cost no wall time."""
    await asyncio.sleep(max(0.0, delay_s))


@dataclass(frozen=True)
class RetryPolicy:
    """How many times to try, how long to wait between tries, and what is worth trying again.

    Frozen because a policy read by a retry loop must not be mutated by a bystander while the loop
    is between attempts — the delays would then not match the ones the trace recorded.

    Attributes:
        attempts: Total attempts, **not** retries.  ``attempts=1`` means "never retry".  The loop
            is written against this because it is the number the budget layer charges: a call is
            priced once, and its retries are priced as the same call.
        base_delay_s: The delay after the first failure, before jitter.
        max_delay_s: Ceiling for the exponential term.  A cap is what keeps attempt 9 from
            sleeping for hours while a killed run's socket sits open.
        jitter: Fraction in ``[0, 1]`` of the delay that may be removed, derived deterministically
            from :attr:`seed`.  Removal-only (never ``1 + jitter``) so the cap stays a real
            ceiling.  1.0 is not full jitter; a policy that wants full jitter wants
            ``base_delay_s`` near zero instead.
        seed: Seed for the jitter stream.  Any int is reproducible; the default is a fixed
            constant *on purpose*, so a run that was given no seed is still replayable.  Seeding
            from the clock instead would make ``delay_ms`` unreproducible, and no test or replay
            could assert a delay sequence at all.
        retry_on: Exception types that are the *caller's* declaration of retryable, defaulting to
            :data:`DEFAULT_RETRY_ON` (the project's ``TransientError`` family).  A type listed here
            is retried; a ``TransientError`` carrying ``retryable=False`` is not, unless the caller
            names that exact class, because :class:`~vigil.errors.DeadlineExceeded` subclasses
            ``TransientError`` while meaning "stop" — retrying a passed deadline would keep a dead
            run alive.  See :func:`is_retryable` for the full rule.
    """

    attempts: int = 4
    base_delay_s: float = 0.25
    max_delay_s: float = 8.0
    jitter: float = 0.25
    seed: int = 0x5EED
    retry_on: tuple[type[BaseException], ...] = field(default_factory=lambda: DEFAULT_RETRY_ON)

    def __post_init__(self) -> None:
        """Reject a policy that cannot mean what it says, at construction rather than at 3 a.m.

        A policy is built once from config, so failing here turns a misconfiguration into a
        startup error instead of a run that silently never retried (``attempts=0``) or one that
        slept for a negative time.
        """
        if self.attempts < 1:
            raise ValueError(f"attempts must be >= 1, got {self.attempts}")
        if self.base_delay_s < 0 or self.max_delay_s < 0:
            raise ValueError("base_delay_s and max_delay_s must be >= 0")
        if self.max_delay_s < self.base_delay_s:
            raise ValueError("max_delay_s must be >= base_delay_s")
        if not 0.0 <= self.jitter <= 1.0:
            raise ValueError(f"jitter must be in [0, 1], got {self.jitter}")


def is_retryable(error: BaseException, policy: RetryPolicy) -> bool:
    """Whether *error* may be retried under *policy*.

    Two errors are refused unconditionally, whatever the policy says, because retrying them is
    never correct: :class:`~vigil.errors.Cancelled` (the caller asked us to stop) and
    :class:`~vigil.errors.PermanentError` (another attempt cannot change the answer).  A caller
    who lists ``Exception`` in ``retry_on`` therefore still does not retry a kill — which is the
    point of making these checks structural rather than declarative.

    With the default predicate the project's taxonomy decides: ``TransientError`` carrying
    ``retryable=True``.  The flag is checked and not merely the type, because
    :class:`~vigil.errors.DeadlineExceeded` subclasses ``TransientError`` while carrying
    ``retryable=False``; retrying a passed deadline would keep a dead run alive for another
    ``attempts`` budget units.

    A caller-supplied ``retry_on`` is authoritative — the caller knows its transport — so a type
    listed explicitly is retried even if it is a ``TransientError`` with ``retryable=False``.  The
    one thing it cannot do is opt into a *different* type that is itself non-retryable: listing
    ``TransientError`` admits ``DeadlineExceeded`` by the letter of the type and is refused here,
    because the flag exists precisely for that subclass.  Naming ``DeadlineExceeded`` is how a
    caller who really means it says so; the alternative — treating the type as sufficient — would
    make ``retryable=False`` unreachable for every ``TransientError`` subclass.
    """
    if isinstance(error, (Cancelled, PermanentError)):
        return False
    listed = isinstance(error, policy.retry_on)
    if not listed:
        return False
    if isinstance(error, TransientError) and not error.retryable:
        return type(error) in policy.retry_on
    return True


def _retry_after_s(error: BaseException) -> float | None:
    """The dependency's own "not before" hint in seconds, or ``None`` when it gave none.

    ``RateLimited.retry_after_s`` wins over the inherited ``retry_after`` when both are present,
    because the subclass field is the one the GitHub path parses out of the ``Retry-After``
    header and the base field is then a redundant copy of it.  A non-finite, non-numeric or
    negative value is treated as absent: a nonsense hint must not become a negative or infinite
    sleep.
    """
    raw: object = None
    if isinstance(error, RateLimited) and error.retry_after_s is not None:
        raw = error.retry_after_s
    elif isinstance(error, TransientError):
        raw = error.retry_after
    if raw is None:
        return None
    try:
        value = float(raw)  # type: ignore[arg-type]  # a header parse may hand us a str
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return value


def _exponential_delay_s(policy: RetryPolicy, exponent: int) -> float:
    """``min(max_delay_s, base_delay_s * 2 ** exponent)`` without ever overflowing.

    Doubling in a loop and stopping at the cap rather than computing ``2.0 ** exponent`` is not
    micro-optimisation: ``2.0 ** 5000`` raises :class:`OverflowError` in CPython (it does not
    silently become ``inf`` as the C float path does), and a policy with a huge ``max_delay_s``
    plus an absurd attempt number is reachable through config.  A retry loop that dies of an
    arithmetic error while computing a backoff would be a memorable way to fail a run.
    """
    delay = policy.base_delay_s
    for _ in range(exponent):
        if delay >= policy.max_delay_s:
            return policy.max_delay_s
        delay *= 2.0
    return min(delay, policy.max_delay_s)


def _jitter_unit(seed: int, attempt: int) -> float:
    """A reproducible ``[0, 1)`` draw for one attempt, derived from ``(seed, attempt)``.

    ``random.Random`` is seeded with a *digest* of the pair rather than the pair itself: it accepts
    no tuple seed, and the built-in ``hash()`` is randomized per process for ``str`` keys, so the
    pair is hashed here with SHA-256 instead.  A digest is version-stable in a way that nothing
    else in this neighbourhood is — CPython's ``random`` scheduling of a given int seed has not
    changed across the supported versions, and if it ever did, the pinned delay sequences in
    ``tests/reliability/test_retry.py`` are the tripwire that would catch it.
    """
    material = f"{seed}:{attempt}".encode()
    return int.from_bytes(hashlib.sha256(material).digest()[:8], "big") / float(1 << 64)


def backoff_delay_s(attempt: int, policy: RetryPolicy, error: BaseException | None = None) -> float:
    """Seconds to wait *after* ``attempt`` (1-based), before the next one.

    Pure: same arguments, same float, no clock and no global RNG.  The shape is::

        cap   = min(max_delay_s, base_delay_s * 2 ** (attempt - 1))
        delay = cap * (1 - jitter * u)          with u = _jitter_unit(seed, attempt) in [0, 1)
        delay = max(delay, error.retry_after)   when the dependency asked for a floor

    Two trade-offs are deliberate.  Jitter only ever *reduces* the exponential term, so a herd of
    retries that started together spreads out while ``max_delay_s`` stays an honest upper bound;
    multiplying up instead would make the documented cap false.  And the draw is derived from
    ``(seed, attempt)`` alone rather than from one running stream, so attempt ``k``'s delay does
    not depend on how many other retries happened elsewhere in the process: with a shared stream a
    concurrent phase would silently shift this run's sleeps and break replay.

    ``error`` is optional so a delay can be computed for a hypothetical failure (dashboards,
    tests); without it the ``retry_after`` floor is simply not applied.
    """
    if attempt < 1:
        raise ValueError(f"attempt must be >= 1, got {attempt}")
    capped = _exponential_delay_s(policy, attempt - 1)
    if policy.jitter > 0.0:
        capped *= 1.0 - policy.jitter * _jitter_unit(policy.seed, attempt)
    delay = capped
    floor = _retry_after_s(error) if error is not None else None
    if floor is not None and floor > delay:
        delay = floor
    return round(delay, _DELAY_DP)


async def with_retry[T](
    fn: Callable[[], Awaitable[T]],
    *,
    policy: RetryPolicy,
    cancel: Cancellable | None = None,
    on_attempt: AttemptHook | None = None,
    sleep: Callable[[float], Awaitable[None]] | None = None,
) -> T:
    """Call *fn*, retry it per *policy*, and return its first successful result.

    Args:
        fn: A zero-argument factory for one attempt.  It must build a **fresh** awaitable per
            call: re-awaiting a coroutine object raises ``RuntimeError``, so the factory shape
            makes that footgun unrepresentable instead of documented.
        policy: Attempts, backoff and retry predicate.
        cancel: Kill token, checked **before every attempt and before every sleep**.  Checking
            before the sleep is what makes a kill during a backoff take effect now rather than
            "after this 8 second nap"; checking before the attempt is what stops a queued retry
            from starting new work after the run was told to stop.
        on_attempt: Observability hook, called after every attempt including the last.  It runs on
            the caller's stack, so it must not raise: an exception from it is a bug the caller
            owns, and it would replace the error being retried.
        sleep: Injected sleeper, defaulting to :func:`asyncio.sleep`.  Tests pass a recorder so
            the suite costs no wall time; MOD-15 passes ``clock.sleep`` so that a replay advances
            a virtual timeline instead of blocking.

    Returns:
        Whatever *fn* returned on the attempt that succeeded.

    Raises:
        BaseException: The **original** last error, re-raised with its own traceback (a bare
            ``raise``, never ``raise X from Y``).  Wrapping it would hide the dependency's
            exception type from the caller's ``except`` clauses and from the error taxonomy — the
            retry loop's job is to give up, not to relabel the failure.
        Cancelled: As soon as the token has fired, before the next attempt or the next sleep.
        ValueError: If ``attempts`` is below 1 (also enforced by :class:`RetryPolicy`).

    A non-retryable error is final on the attempt that raised it, even though a later attempt
    might have succeeded: "the first permanent answer wins" is the honest reading of a taxonomy,
    and a policy that retried it anyway would make
    :class:`~vigil.errors.PermanentError` decorative.
    """
    if policy.attempts < 1:  # RetryPolicy already refuses this; kept for direct-call safety
        raise ValueError(f"attempts must be >= 1, got {policy.attempts}")
    sleeper = _asleep if sleep is None else sleep

    for attempt in range(_FIRST_ATTEMPT, policy.attempts + 1):
        if cancel is not None:
            cancel.check()
        error: BaseException | None = None
        try:
            result = await fn()
        except BaseException as exc:  # noqa: BLE001 - re-raised below, never swallowed
            error = exc
        else:
            if on_attempt is not None:
                on_attempt(attempt, None, 0.0)
            return result

        final = attempt >= policy.attempts or not is_retryable(error, policy)
        if final:
            if on_attempt is not None:
                on_attempt(attempt, error, 0.0)
            raise error  # bare raise: same object, same traceback, nothing wrapped
        delay = backoff_delay_s(attempt, policy, error)
        if on_attempt is not None:
            on_attempt(attempt, error, delay)
        if cancel is not None:
            cancel.check()  # a kill that landed while fn ran must win over the backoff
        await sleeper(delay)

    # Unreachable: the final iteration either returns or raises.  Kept so a future edit that drops
    # one of those paths fails loudly instead of returning None where a T was promised.
    raise AssertionError("with_retry loop exited without a result")  # pragma: no cover
