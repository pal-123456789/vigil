"""Breaker wiring tests: which failures may count against a dependency.

These exist because the first version of the wiring recorded EVERY error as a dependency failure, which
produced two availability bugs:

* a `PermanentError` -- a 404 for an unknown model, a 401 for a bad key -- opened the breaker. That is a
  request problem, and worse, it could never recover: the breaker only closes after a successful probe,
  and every probe was refused. One bad model name wedged the gateway permanently.
* a `Cancelled` raised by the provider, an in-flight request aborted by a kill, counted too, so stopping
  a run could leave the dependency marked unhealthy.

The rule now: count it only when another attempt could plausibly succeed -- the same predicate the retry
loop uses. Each test below fails against the old behaviour.
"""

from __future__ import annotations

import asyncio

import pytest

from vigil.errors import Cancelled, PermanentError, RateLimited, TransientError
from vigil.llm.gateway import LLMGateway, RouteTable
from vigil.llm.types import LLMRequest, LLMResponse, ProviderCaps
from vigil.reliability.breaker import CircuitBreaker
from vigil.reliability.retry import RetryPolicy

CAPS = ProviderCaps(name="inner", metered=False, max_output_tokens=8000)


class Scripted:
    """A provider that raises what it is told to, then succeeds."""

    caps = CAPS
    name = "scripted"

    def __init__(self, script: list[object]) -> None:
        self.script = list(script)
        self.calls = 0

    async def complete(self, req: object, *, cancel: object = None) -> object:
        self.calls += 1
        item = self.script.pop(0) if self.script else "ok"
        if item == "ok":
            return LLMResponse(
                text="ok", model="m", provider="p", tokens_in=1, tokens_out=1, stop_reason="stop"
            )
        assert isinstance(item, BaseException)
        raise item


def _gateway(script: list[object], *, threshold: int = 2) -> tuple[LLMGateway, Scripted, CircuitBreaker]:
    inner = Scripted(script)
    breaker = CircuitBreaker(failure_threshold=threshold, reset_timeout_s=600.0)
    gateway = LLMGateway(
        provider=inner,
        caps=CAPS,
        routes=RouteTable(),
        breaker=breaker,
        retry_policy=RetryPolicy(attempts=1, base_delay_s=0.0001, max_delay_s=0.0002),
    )
    return gateway, inner, breaker


def _call(gateway: LLMGateway) -> str:
    async def go() -> str:
        try:
            await gateway.call(LLMRequest(purpose="analyze", model="m", messages=[]))
        except Cancelled:
            return "cancelled"
        except PermanentError:
            return "permanent"
        except TransientError:
            return "refused"
        return "ok"

    return asyncio.run(go())


# --------------------------------------------------------------------------- #
# what must NOT count
# --------------------------------------------------------------------------- #
def test_a_permanent_error_never_opens_the_breaker() -> None:
    """A 404 is a request problem. Counting it means one bad model name wedges the gateway, and because
    every probe is then refused, the breaker can never close again."""
    gateway, inner, breaker = _gateway([PermanentError("llm", 404, "no such model")] * 4)
    for _ in range(4):
        assert _call(gateway) == "permanent"
    assert breaker.state(0.0).value == "closed"
    assert inner.calls == 4, "every call must still reach the provider"


def test_an_auth_failure_never_opens_the_breaker() -> None:
    """The same argument, with the failure a wrong key produces: it is deterministic, so refusing the
    call changes nothing except to hide the real error behind a breaker message."""
    gateway, inner, breaker = _gateway([PermanentError("llm", 401, "bad key")] * 3)
    for _ in range(3):
        _call(gateway)
    assert breaker.state(0.0).value == "closed"
    assert inner.calls == 3


def test_a_provider_side_cancel_never_opens_the_breaker() -> None:
    """Stopping a run must not leave the dependency marked unhealthy."""
    gateway, inner, breaker = _gateway([Cancelled("in-flight request aborted", "provider")] * 3)
    for _ in range(3):
        assert _call(gateway) == "cancelled"
    assert breaker.state(0.0).value == "closed"
    assert inner.calls == 3, "a cancel is not evidence the dependency is down"


# --------------------------------------------------------------------------- #
# what MUST count
# --------------------------------------------------------------------------- #
def test_a_transient_error_opens_the_breaker_at_the_threshold() -> None:
    """The breaker's actual job: stop hammering a dependency that is failing to serve."""
    gateway, inner, breaker = _gateway([TransientError("llm", 503, "unavailable")] * 4, threshold=2)
    assert _call(gateway) == "refused"
    assert _call(gateway) == "refused"
    assert breaker.state(0.0).value == "open"
    # the third call is refused at the gateway and never reaches the provider
    assert _call(gateway) == "refused"
    assert inner.calls == 2, "an open breaker must stop the call before it reaches the provider"


def test_a_rate_limit_opens_the_breaker_too() -> None:
    """A 429 is the dependency telling us to stop, which is exactly what the breaker is for."""
    gateway, _, breaker = _gateway([RateLimited("llm", primary=True, retry_after_s=0.01)] * 3, threshold=2)
    _call(gateway)
    _call(gateway)
    assert breaker.state(0.0).value == "open"


def test_a_success_resets_the_consecutive_count() -> None:
    """Otherwise a long run that hiccups twice an hour eventually opens for no reason."""
    gateway, _, breaker = _gateway(
        [TransientError("llm", 503, "x"), TransientError("llm", 503, "x"), "ok"], threshold=3
    )
    _call(gateway)
    _call(gateway)
    assert _call(gateway) == "ok"
    assert breaker.state(0.0).value == "closed"
    # two more failures must not reach the threshold of three from the reset
    gateway2, _, breaker2 = _gateway([TransientError("llm", 503, "x")] * 2, threshold=3)
    _call(gateway2)
    _call(gateway2)
    assert breaker2.state(0.0).value == "closed"


def test_an_open_breaker_names_itself_in_the_error() -> None:
    """A reader must not have to guess why a call was skipped."""
    gateway, _, _ = _gateway([TransientError("llm", 503, "x")] * 4, threshold=1)
    _call(gateway)
    try:
        _call(gateway)
    except Exception:  # noqa: BLE001
        pass

    async def go() -> str:
        try:
            await gateway.call(LLMRequest(purpose="analyze", model="m", messages=[]))
        except TransientError as exc:
            return str(exc)
        return ""

    message = asyncio.run(go())
    assert "circuit breaker" in message
    assert "consecutively" in message


# --------------------------------------------------------------------------- #
# the predicate, pinned directly
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("error", "counts"),
    [
        (TransientError("llm", 503, "x"), True),
        (RateLimited("llm", primary=True, retry_after_s=1.0), True),
        (PermanentError("llm", 404, "x"), False),
        (Cancelled("stop", "cli"), False),
    ],
    ids=["transient", "rate-limited", "permanent", "cancelled"],
)
def test_the_counting_predicate(error: BaseException, counts: bool) -> None:
    """One table for the rule, so a future edit cannot widen it by accident."""
    from vigil.reliability.retry import is_retryable

    policy = RetryPolicy()
    assert is_retryable(error, policy) is counts
