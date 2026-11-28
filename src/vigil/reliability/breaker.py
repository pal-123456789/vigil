"""A circuit breaker, so a dead dependency stops being hammered.

The breaker is a small state machine in front of a dependency: after ``failure_threshold``
consecutive failures it opens and refuses calls outright, and after ``reset_timeout_s`` it lets a
bounded number of probe calls through to find out whether the dependency came back.  It exists so
that a run that has already lost GitHub spends its remaining budget somewhere useful instead of
spending it all on timeouts that were never going to succeed.

Two design choices carry the module:

* **``now`` is passed in, never read.**  ``snapshot()`` calls no clock, so a test can drive a
  30-second reset timeout in a microsecond and a replay can reproduce a breaker's whole history
  from the traced ``now`` values.  The cost is that callers must thread a monotonic seconds float
  through every call; a class that read ``time.monotonic()`` itself would be a line shorter to
  call and impossible to test honestly.
* **HALF_OPEN is derived, not stored.**  The state is computed from
  ``(failures, opened_at, now, half_open counters)``, so there is no transition to forget to
  record and no way for the stored state and the elapsed time to disagree.

Layering (AGENT.md §2): L2 — it needs :mod:`vigil.util.canon` (L0) to keep :meth:`snapshot`
JSON-safe, and nothing else outside the standard library.

Known weakness, named rather than hidden: this class is not thread-safe and holds no lock.  A
breaker shared across threads must be guarded by its caller, because the check-then-act in
:meth:`allow` (transition to HALF_OPEN, then admit a probe) is not atomic.  Vigil's retry loops
run on one event loop, where the read-modify-write between two awaits is not interleaved.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from vigil.util.canon import canon, round6

__all__ = ["FAILURES_KEY", "OPENED_AT_KEY", "SINCE_KEY", "STATE_KEY", "BreakerState", "CircuitBreaker"]

#: Snapshot keys.  Exported so the trace writer and its tests share one spelling rather than
#: repeating string literals that could drift apart silently.
STATE_KEY = "state"
FAILURES_KEY = "failures"
SINCE_KEY = "since"
OPENED_AT_KEY = "opened_at"

_DEFAULT_OPENED_AT = 0.0


class BreakerState(StrEnum):
    """The three breaker states.

    A ``StrEnum`` rather than ``(str, Enum)``: the members *are* strings, so ``state(now) ==
    "open"`` works and the value canonicalises to itself with no ``.value`` dance at the call site.
    The trade-off is that ``repr`` is less obviously an enum, which matters only when reading a
    failure by eye.
    """

    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


@dataclass
class CircuitBreaker:
    """A consecutive-failure breaker with a single-flight-ish half-open probe window.

    The counter is *consecutive* failures: one success in CLOSED resets it, because the question
    the breaker answers is "is this dependency failing right now", and a 99%-available dependency
    would otherwise open after three failures spread over an hour.  The trade-off is that a
    dependency failing half the time never opens; that is the intended reading of
    ``failure_threshold`` and the alternative (a sliding window) needs a clock and a memory this
    module deliberately does not have.

    Attributes:
        failure_threshold: Consecutive failures in CLOSED that open the breaker.  Must be >= 1.
        reset_timeout_s: Seconds OPEN must last before a probe is admitted.  Must be >= 0.
        half_open_successes: Successes needed in HALF_OPEN to close.  Must be >= 1.  More than one
            means the breaker demands repeated evidence before trusting the dependency again,
            which costs a few extra probe calls and avoids flapping closed on a single lucky
            response.

    The HALF_OPEN probe budget is ``half_open_successes`` calls *in flight or already won*, so a
    fan-out of callers still cannot stampede a dependency that has just come back — a budget is
    booked by :meth:`allow` and released by :meth:`record_success` or :meth:`record_failure`.

    # shortcut: an admitted probe whose outcome is never recorded holds its slot until the breaker
    leaves HALF_OPEN (close or reopen), because this module has no clock of its own and cannot age
    a slot out.  A caller that admits and then vanishes — a cancelled task, a process that died —
    can therefore keep HALF_OPEN refusing until the next kill or restart.  The alternative, letting
    outcomes-less admissions time out, needs a second timer and a second ``now``; the alternative
    of no in-flight cap trades a wedged breaker for a thundering herd on recovery.
    """

    failure_threshold: int = 3
    reset_timeout_s: float = 30.0
    half_open_successes: int = 2
    _failures: int = field(default=0, init=False, repr=False)
    _opened_at: float | None = field(default=None, init=False, repr=False)
    _half_open_wins: int = field(default=0, init=False, repr=False)
    _half_open_in_flight: int = field(default=0, init=False, repr=False)

    def __post_init__(self) -> None:
        """Refuse thresholds that cannot be satisfied, rather than opening on the first failure.

        ``half_open_successes=0`` would close the breaker without a single successful call, which
        is a closed breaker wearing a probe's clothing.
        """
        if self.failure_threshold < 1:
            raise ValueError(f"failure_threshold must be >= 1, got {self.failure_threshold}")
        if self.reset_timeout_s < 0:
            raise ValueError(f"reset_timeout_s must be >= 0, got {self.reset_timeout_s}")
        if self.half_open_successes < 1:
            raise ValueError(f"half_open_successes must be >= 1, got {self.half_open_successes}")

    # ------------------------------------------------------------------ state

    def state(self, now: float) -> BreakerState:
        """The state at *_now* (monotonic seconds).

        ``now`` must not go backwards between calls on one breaker: the elaboration
        ``now - opened_at >= reset_timeout_s`` would then report OPEN for longer than the timeout,
        which is conservative (calls are refused, never wrongly admitted) but not what the clock
        said.  A caller with a non-monotonic clock has a bug this module cannot paper over.
        """
        if self._opened_at is None:
            return BreakerState.CLOSED
        if now - self._opened_at < self.reset_timeout_s:
            return BreakerState.OPEN
        return BreakerState.HALF_OPEN

    def allow(self, now: float) -> bool:
        """Whether a call may proceed at *now*.

        CLOSED always admits.  OPEN refuses.  HALF_OPEN admits while fewer than
        ``half_open_successes`` probes are outstanding or already successful — the "single flight"
        of the classic breaker, softened to exactly the number of probes the close rule needs, so
        that ``half_open_successes=2`` does not require two serialized timeouts to close while a
        fan-out of fifty callers still cannot stampede a dependency that just came back.

        This method **mutates**: admitting a probe in HALF_OPEN books one unit of the probe budget,
        which :meth:`record_success` or :meth:`record_failure` releases.  A method named ``allow``
        that silently consumed a budget is a trap, hence this note; the alternative (a pure
        ``allow`` that books nothing) is the thundering herd the breaker exists to prevent.
        """
        if self._failures >= self.failure_threshold and self._opened_at is None:
            # Unreachable by construction: reaching the threshold always sets _opened_at.  Kept as
            # a guard so a future edit to record_failure fails closed (refuse) rather than open.
            return False
        state = self.state(now)
        if state is BreakerState.CLOSED:
            return True
        if state is BreakerState.OPEN:
            return False
        if self._half_open_wins + self._half_open_in_flight >= self.half_open_successes:
            return False
        self._half_open_in_flight += 1
        return True

    # ------------------------------------------------------------------ outcomes

    def record_success(self, now: float) -> None:
        """Record one successful call.

        In CLOSED this is what makes the failures *consecutive*.  In HALF_OPEN it counts toward
        closing; once ``half_open_successes`` are in, the breaker closes and forgets the outage.
        In OPEN a success cannot occur through :meth:`allow` (it refuses), so a caller reporting
        one is reporting a success for a call the breaker did not admit; it is treated like a
        CLOSED success rather than trusted as a probe, so a confused caller cannot close the
        breaker by assertion.
        """
        state = self.state(now)
        if state is BreakerState.HALF_OPEN:
            self._half_open_in_flight = max(0, self._half_open_in_flight - 1)
            self._half_open_wins += 1
            if self._half_open_wins >= self.half_open_successes:
                self._close()
            return
        self._failures = 0

    def record_failure(self, now: float) -> None:
        """Record one failed call.

        In CLOSED the count rises and the threshold opens the breaker.  In HALF_OPEN **one**
        failure reopens it and restarts the timer from *now*: a probe that failed is the
        dependency saying it is still broken, and waiting out the rest of the old window would
        hammer it again immediately.  In OPEN this only refreshes the timer, which a caller that
        retried past ``allow`` (or a second process) can legitimately do.
        """
        state = self.state(now)
        if state is BreakerState.HALF_OPEN:
            self._open(now)
            return
        if state is BreakerState.OPEN:
            self._opened_at = now
            return
        self._failures += 1
        if self._failures >= self.failure_threshold:
            self._open(now)

    # ------------------------------------------------------------------ trace

    def snapshot(self, now: float | None = None) -> dict[str, Any]:
        """A JSON-safe view for the trace: state, consecutive failures, and the outage's age.

        The keys are fixed and every value survives :func:`vigil.util.canon.canon` with
        ``allow_nan=False``: the state is its ``str`` value (not an enum object), the counters are
        ints, and every float passes through ``round6`` — which also refuses NaN and infinity, so
        a snapshot can never smuggle a non-finite number into a digest.  ``since`` is the seconds
        elapsed since the outage began (the moment the breaker opened), or ``None`` in CLOSED.

        ``now`` is optional and defaults to ``_DEFAULT_OPENED_AT`` so that ``snapshot()`` stays
        callable with no argument, as the API promises.  Passing ``now`` is what makes ``since``
        meaningful; without it the age is merely non-negative.  The canonical form of the dict is
        consumed by the trace writer, so the *keys* are stable and the *values* are reproducible:
        the same driven ``now`` sequence always yields the same snapshot bytes.
        """
        moment = _DEFAULT_OPENED_AT if now is None else now
        opened_at = self._opened_at
        since: float | None = None
        if opened_at is not None:
            since = round6(max(0.0, moment - opened_at))
        payload: dict[str, Any] = {
            STATE_KEY: self.state(moment).value,
            FAILURES_KEY: int(self._failures),
            SINCE_KEY: since,
            OPENED_AT_KEY: None if opened_at is None else round6(opened_at),
        }
        canon(payload)  # fail here, in the producer, rather than at the digest in the writer
        return payload

    # ------------------------------------------------------------------ internals

    def _open(self, now: float) -> None:
        """Enter OPEN at *now*, dropping both half-open counters.

        ``_failures`` is reset as well: the threshold is a measure of the failures that led to
        this outage, and leaving it above the threshold would make every later bookkeeping step
        have to remember that the counter is meaningless while open.
        """
        self._opened_at = now
        self._failures = 0
        self._half_open_wins = 0
        self._half_open_in_flight = 0

    def _close(self) -> None:
        """Enter CLOSED with a clean slate: no timer, no counters, no memory of the outage."""
        self._opened_at = None
        self._failures = 0
        self._half_open_wins = 0
        self._half_open_in_flight = 0
