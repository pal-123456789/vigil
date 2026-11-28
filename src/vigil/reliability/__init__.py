"""Reliability primitives: bounded retries and a circuit breaker.

Two failure-handling decisions live here and nothing else does:

* :mod:`vigil.reliability.retry` decides whether a failed call gets another attempt, how long it
  waits, and which errors are never worth another attempt.
* :mod:`vigil.reliability.breaker` decides whether a call is admitted at all, so a dead dependency
  stops consuming a run's budget on attempts that cannot succeed.

Both are pure with respect to time — the retry loop's sleeps come from an injected sleeper, and
the breaker takes ``now`` as an argument — which is what makes a whole retry/backoff/recovery
history reproducible in a test and in a replay.  Neither module imports a transport, a clock or the
concrete kill token (AGENT.md §2: these are L1/L2 and depend on ``errors``, ``util/canon`` and the
structural ``util/aio.Cancellable`` protocol only).
"""

from __future__ import annotations

from vigil.reliability.breaker import BreakerState, CircuitBreaker
from vigil.reliability.retry import AttemptHook, RetryPolicy, backoff_delay_s, is_retryable, with_retry

__all__ = [
    "AttemptHook",
    "BreakerState",
    "CircuitBreaker",
    "RetryPolicy",
    "backoff_delay_s",
    "is_retryable",
    "with_retry",
]
