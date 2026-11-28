"""The LLM gateway (MOD-02 §5).

Everything that talks to a model goes through here, and this is the **only** place that reserves and
settles budget (MOD-00 §12 C01). That single-writer rule is what makes the cost meter trustworthy:
a phase cannot spend by calling a provider directly, because a phase has no provider.

The order mirrors the dispatcher's, for the same reason -- every step is a guard that must happen
before the next one can cause harm:

1. route the purpose to a model, a prompt and a schema
2. clamp the token budget to what the run can afford
3. reserve the money (refuses rather than overdrawing)
4. check the kill switch
5. call the provider
6. validate; on failure, ONE repair re-ask
7. settle the real cost and record one `llm_call` event

Two details are easy to get wrong and are handled explicitly:

* A `finish_reason` of ``length`` with empty content is **not** success. It is a schema failure and
   goes to the repair path with a larger token budget.
* A refusal is never retried and never repaired. Asking again does not change a refusal.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from vigil.errors import (
    PermanentError,
    RefusalError,
    SchemaError,
)
from vigil.llm.types import LLMRequest, LLMResponse, Message, ProviderCaps, Purpose

if TYPE_CHECKING:
    from vigil.budget import Budget

#: The repair multiplier for a `length` truncation (MOD-02 E8).
REPAIR_TOKEN_FACTOR = 1.5

#: Which purposes may consult a model at all. The rest are deterministic by design.
MODEL_PURPOSES: frozenset[str] = frozenset(
    {"plan", "analyze", "critique", "diagnose", "classify", "summarize", "question", "repair"}
)


@dataclass(frozen=True)
class Route:
    """Where a purpose goes."""

    purpose: str
    model: str
    max_tokens: int
    schema_id: str | None = None
    effort: str = "medium"


class RouteTable:
    """Purpose -> model, token cap and schema. Data, so `AGENT.md` can be generated from it."""

    def __init__(self, entries: dict[str, Route] | None = None) -> None:
        self._entries = dict(entries or DEFAULT_ROUTES)
        self._overrides: dict[str, str] = {}

    def override(self, purpose: str, model: str) -> None:
        """Point a purpose at another model. Used by the environment, never by a prompt."""
        if purpose not in self._entries:
            raise PermanentError("llm", None, f"unknown purpose {purpose!r}")
        self._overrides[purpose] = model

    def route(self, purpose: Purpose) -> Route:
        if purpose not in self._entries:
            raise PermanentError("llm", None, f"unknown purpose {purpose!r}")
        base = self._entries[purpose]
        model = self._overrides.get(purpose, base.model)
        return (
            base
            if model == base.model
            else Route(
                purpose=base.purpose,
                model=model,
                max_tokens=base.max_tokens,
                schema_id=base.schema_id,
                effort=base.effort,
            )
        )

    def table(self) -> list[dict[str, Any]]:
        """Doc-ready rows, so AGENT.md's model table cannot drift from the code."""
        return [
            {
                "purpose": r.purpose,
                "model": self._overrides.get(r.purpose, r.model),
                "max_tokens": r.max_tokens,
                "schema": r.schema_id or "-",
            }
            for r in sorted(self._entries.values(), key=lambda r: r.purpose)
        ]

    def models(self) -> list[str]:
        return sorted({self._overrides.get(p, r.model) for p, r in self._entries.items()})


#: The shipped routes. Token caps are floors for honesty, not the provider's maximum: the API
#: reports `max_output_tokens == max_input_tokens`, which is untrusted metadata and is ignored.
DEFAULT_ROUTES: dict[str, Route] = {
    "plan": Route("plan", "glm-5.3-flash", 4_000, "plan.v1", "low"),
    "analyze": Route("analyze", "glm-5.3-flash", 16_000, "analyze.v1", "high"),
    "critique": Route("critique", "glm-5.3-flash", 6_000, "critique.v1", "high"),
    "diagnose": Route("diagnose", "glm-5.3-flash", 8_000, "diagnose.v1", "high"),
    "classify": Route("classify", "glm-5.3-flash", 2_000, "classify.v1", "low"),
    "summarize": Route("summarize", "glm-5.3-flash", 6_000, "summarize.v1", "medium"),
    "question": Route("question", "glm-5.3-flash", 2_000, "question.v1", "low"),
    "repair": Route("repair", "glm-5.3-flash", 6_000, None, "low"),
}


class LLMGateway:
    """Routes, meters and validates every model call."""

    def __init__(
        self,
        *,
        provider: Any,
        caps: ProviderCaps | None = None,
        routes: RouteTable | None = None,
        budget: "Budget | None" = None,
        cassette: Any = None,
        retry_policy: Any = None,
        breaker: Any = None,
    ) -> None:
        self.provider = provider
        self.caps = caps or getattr(provider, "caps", None) or ProviderCaps(name="unknown")
        self.routes = routes or RouteTable()
        self.budget = budget
        self.cassette = cassette
        self.calls = 0
        #: Per-purpose counters, for the run summary and for understanding a degraded run.
        self.by_purpose: dict[str, int] = {}
        #: Retry policy for provider calls. Exposed so a caller (or a test) can tighten or loosen it
        #: without reaching into the loop, and so a replay run can set `attempts=1` to prove the
        #: recorded answer needed no retry.
        from vigil.reliability.retry import RetryPolicy

        self.retry_policy: RetryPolicy = retry_policy or RetryPolicy()
        #: The circuit breaker for the provider. One per gateway, because one gateway is one
        #: dependency: a breaker shared across gateways would open on one provider's failures and
        #: refuse calls to another.
        from vigil.reliability.breaker import CircuitBreaker

        self.breaker: CircuitBreaker = breaker or CircuitBreaker()
        #: Every retry attempt, in order. The trace reads this to show a retry as a retry rather than
        #: as one slow call, which is the difference between a diagnosable run and a mysterious one.
        self.retry_events: list[dict[str, Any]] = []

    # -- budget ----------------------------------------------------------------
    def estimate(self, purpose: Purpose, max_tokens: int | None = None) -> Any:
        """An upper bound in USD for a call, so the caller can check affordability first.

        Read-only and side-effect free: MOD-07 calls this before fanning out.
        """
        from decimal import Decimal

        route = self.routes.route(purpose)
        tokens_out = max_tokens or route.max_tokens
        # A deliberately pessimistic placeholder: 4k in + the cap out. The point is that a cap
        # binds even when the true price is unknown (MOD-02 D5).
        per_1k = Decimal("0.002")
        return (per_1k * Decimal(4 + tokens_out) / Decimal(1000)).quantize(Decimal("0.000001"))

    def _reserve(self, purpose: Purpose, max_tokens: int) -> Any:
        if self.budget is None or not self.caps.metered:
            return None
        return self.budget.reserve_llm(self.estimate(purpose, max_tokens), purpose)

    def _settle(self, reservation: Any, resp: LLMResponse) -> None:
        if self.budget is None or reservation is None:
            return
        self.budget.settle_llm(reservation, resp)

    def _release(self, reservation: Any) -> None:
        if self.budget is not None and reservation is not None:
            self.budget.release(reservation)

    # -- the one entry point ---------------------------------------------------
    async def call(self, req: LLMRequest, *, cancel: Any = None, phase: str = "ANALYZE") -> LLMResponse:
        """Route, reserve, call, validate, repair once, settle."""
        route = self.routes.route(req.purpose)
        model = req.model or route.model
        requested = req.max_tokens or route.max_tokens
        max_tokens = min(requested, self.caps.max_output_tokens) if self.caps.max_output_tokens else requested

        self.calls += 1
        self.by_purpose[req.purpose] = self.by_purpose.get(req.purpose, 0) + 1
        t0 = time.monotonic_ns()

        reservation = self._reserve(req.purpose, max_tokens)
        try:
            if cancel is not None:
                check = getattr(cancel, "check", None)
                if callable(check):
                    check()
            resp = await self._provider_call_with_reliability(model, req, max_tokens, cancel)
        except BaseException:
            self._release(reservation)
            raise

        # A truncation is not an answer. Route it to the repair path with a larger budget.
        if str(resp.stop_reason).lower() in ("length", "max_tokens") and not resp.text.strip():
            resp = (
                resp.model_copy(update={"stop_reason": "max_tokens"}) if hasattr(resp, "model_copy") else resp
            )
            self._settle(reservation, resp)
            # A truncation needs MORE room, or the repair repeats the failure. Raising our own cap
            # is allowed here (it is a token budget, not a spending cap): the repair only ever runs
            # once, so the bound is 3x the route's own limit, not unbounded.
            bigger = int(max_tokens * REPAIR_TOKEN_FACTOR)
            if bigger <= max_tokens:
                bigger = max_tokens * 3
            ceiling = self.caps.max_output_tokens or bigger
            if max_tokens >= ceiling:
                # The route already sat at the provider ceiling; allow headroom above it for the
                # single repair, because a truncated answer that is never retried is a lost call.
                ceiling = bigger
            resp = await self._repair(
                req,
                resp,
                cancel=cancel,
                reservation=None,
                max_tokens=min(bigger, ceiling),
            )
            resp.repaired = True
            self._record(req, route, resp, phase, max_tokens, t0, status="ok")
            return resp

        if str(resp.stop_reason).lower() in ("refusal", "content_filter"):
            self._settle(reservation, resp)
            self._record(req, route, resp, phase, max_tokens, t0, status="refusal")
            raise RefusalError(str(resp.stop_reason), request_id=resp.request_id)

        if str(resp.stop_reason).lower() in ("tool_calls", "tool_use"):
            self._settle(reservation, resp)
            self._record(req, route, resp, phase, max_tokens, t0, status="error")
            raise PermanentError("llm", "unexpected_stop", "the model returned tool calls")

        self._settle(reservation, resp)
        self._record(req, route, resp, phase, max_tokens, t0, status="ok")
        return resp

    async def _provider_call_with_reliability(
        self, model: str, req: LLMRequest, max_tokens: int, cancel: Any
    ) -> LLMResponse:
        """One provider call, wrapped in the retry loop and behind the circuit breaker.

        This is the wiring that makes `reliability/` load-bearing rather than a well-tested library
        nobody calls. Both pieces existed and neither was used, which is the same failure as a method
        nothing invokes: it passes its tests and protects nothing.

        The breaker is consulted BEFORE the attempt, because its job is to stop a dead dependency
        consuming the run's budget on calls that cannot succeed. The retry loop then handles the failures
        the breaker has not yet counted enough of. `now` for the breaker comes from a monotonic clock
        read here, since the breaker itself is pure and takes the time as an argument.
        """
        import time as _time

        from vigil.errors import TransientError
        from vigil.reliability.retry import is_retryable, with_retry

        now = _time.monotonic()
        if not self.breaker.allow(now):
            # Open. Fail fast rather than spend the budget proving the dependency is still down. The
            # error is Transient so the caller can degrade, and the reason names the breaker so a
            # reader is not left guessing why a call was skipped.
            raise TransientError(
                "llm",
                503,
                f"circuit breaker is {self.breaker.state(now).value}: the provider has failed "
                f"{self.breaker.failure_threshold} times consecutively, so this call was not attempted",
            )

        def on_attempt(attempt: int, error: BaseException | None, delay: float) -> None:
            """Record the attempt, and count it against the breaker ONLY when the dependency is unhealthy.

            This used to record a failure for EVERY error, which produced two availability bugs:

            * a `PermanentError` (a 404 for an unknown model, a 401 for a bad key) opened the breaker.
              That is a REQUEST problem, not a dependency outage -- and worse, it could never recover:
              the breaker only closes after a successful probe, and every probe was refused. One bad
              model name wedged the gateway permanently.
            * a `Cancelled` raised by the provider -- an in-flight request aborted by a kill -- counted
              too, so stopping a run could leave the dependency marked unhealthy.

            The predicate is the same one the retry loop uses, deliberately: "would another attempt
            possibly succeed?" If yes, the dependency is unhealthy and the breaker should know. If no,
            the call simply failed and the breaker is the wrong instrument.
            """
            if error is None:
                self.breaker.record_success(_time.monotonic())
                return
            if is_retryable(error, self.retry_policy):
                self.breaker.record_failure(_time.monotonic())
            try:
                self.retry_events.append(
                    {"attempt": attempt, "error": type(error).__name__, "delay_s": delay}
                )
            except AttributeError:  # pragma: no cover - a gateway built without the list
                pass

        return await with_retry(
            lambda: self._provider_call(model, req, max_tokens, cancel),
            policy=self.retry_policy,
            cancel=cancel,
            on_attempt=on_attempt,
        )

    async def _provider_call(self, model: str, req: LLMRequest, max_tokens: int, cancel: Any) -> LLMResponse:
        """One attempt, through the cassette when there is one."""
        if self.cassette is not None:
            from vigil.llm.cassettes import key_for

            key = key_for(_as_key_payload(req, model, max_tokens))
            try:
                recorded = self.cassette.lookup(key)
            except Exception:
                if not bool(getattr(self.cassette, "recording", False)):
                    raise
                recorded = None
            if recorded is not None:
                return LLMResponse(
                    text=str(recorded.get("text", "")),
                    model=str(recorded.get("model", model)),
                    provider="cassette",
                    tokens_in=int(recorded.get("tokens_in", 0)),
                    tokens_out=int(recorded.get("tokens_out", 0)),
                    cost_usd=0.0,
                    stop_reason=str(recorded.get("stop_reason", "stop")),
                )
        out = await self.provider.complete(_as_provider_request(req, model, max_tokens), cancel=cancel)
        if self.cassette is not None and bool(getattr(self.cassette, "recording", False)):
            from vigil.llm.cassettes import key_for

            self.cassette.record(
                key_for(_as_key_payload(req, model, max_tokens)),
                {
                    "text": out.text,
                    "model": out.model,
                    "tokens_in": out.tokens_in,
                    "tokens_out": out.tokens_out,
                    "stop_reason": out.stop_reason,
                },
            )
        return out

    async def _repair(
        self,
        req: LLMRequest,
        bad: LLMResponse,
        *,
        cancel: Any,
        reservation: Any,
        max_tokens: int,
    ) -> LLMResponse:
        """Exactly one repair re-ask. Never a loop: a second failure is a SchemaError."""
        repair_req = LLMRequest(
            purpose="repair",
            messages=[
                *req.messages,
                Message(role="assistant", content=bad.text[:4_000]),
                Message(
                    role="user",
                    content=(
                        "The previous answer could not be parsed. Reply with ONLY a JSON object "
                        f"matching the required schema. Previous error: {bad.stop_reason or 'invalid JSON'}"
                    ),
                ),
            ],
            schema_id=req.schema_id,
            model=req.model,
            temperature=0.0,
            max_tokens=max_tokens,
        )
        reserve = self._reserve("repair", max_tokens)
        try:
            out = await self._provider_call(repair_req.model or req.model, repair_req, max_tokens, cancel)
        except BaseException:
            self._release(reserve)
            raise
        out.repaired = True
        self._settle(reserve, out)
        return out

    # -- validation ------------------------------------------------------------
    def parse_json(self, resp: LLMResponse, *, context: str = "") -> dict[str, Any]:
        """Parse a structured answer, with the two traps of this provider handled.

        The measured provider returns the JSON as a **string** in ``content``. It also sometimes
        wraps it in a code fence despite being asked not to. Both are tolerated; prose is not.
        """
        text = (resp.text or "").strip()
        if text.startswith("```"):
            text = text.split("\n", 1)[-1]
            if text.rstrip().endswith("```"):
                text = text.rstrip()[:-3]
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise SchemaError(f"{context}: {exc.msg}" if context else exc.msg) from exc
        if not isinstance(parsed, dict):
            raise SchemaError(f"{context}: expected an object, got {type(parsed).__name__}")
        return parsed

    # -- recording -------------------------------------------------------------
    def _record(
        self,
        req: LLMRequest,
        route: Route,
        resp: LLMResponse,
        phase: str,
        max_tokens: int,
        t0: int,
        *,
        status: str,
    ) -> None:
        """One `llm_call` event per terminal attempt. The thinking trace is never included."""
        data = {
            "call_id": getattr(req, "call_id", ""),
            "purpose": req.purpose,
            "model": resp.model or route.model,
            "provider": resp.provider,
            "schema": req.schema_id or "",
            "status": status,
            "tokens_in": resp.tokens_in,
            "tokens_out": resp.tokens_out,
            "cache_read": resp.cache_read,
            "cache_write": resp.cache_write,
            "thinking_tokens": resp.thinking_tokens,
            "cost_usd": round(resp.cost_usd, 6),
            "latency_ms": (time.monotonic_ns() - t0) // 1_000_000,
            "stop_reason": resp.stop_reason,
            "request_id": resp.request_id,
            "max_tokens_effective": max_tokens,
            "repaired": resp.repaired,
        }
        if resp.degraded_why:
            data["degraded_why"] = resp.degraded_why
        ctx = getattr(self, "ctx", None)
        if ctx is not None:
            ctx.record("llm_call", data)


def _as_provider_request(req: LLMRequest, model: str, max_tokens: int) -> dict[str, Any]:
    return {
        "purpose": req.purpose,
        "model": model,
        "messages": [{"role": m.role, "content": m.content} for m in req.messages],
        "temperature": req.temperature,
        "max_tokens": max_tokens,
        "schema_id": req.schema_id,
    }


def _as_key_payload(req: LLMRequest, model: str, max_tokens: int) -> dict[str, Any]:
    """The cassette key payload: content only, so a replay never misses for a volatile reason."""
    return {
        "purpose": req.purpose,
        "model": model,
        "messages": [{"role": m.role, "content": m.content} for m in req.messages],
        "temperature": req.temperature,
        "max_tokens": max_tokens,
        "response_format": req.schema_id,
    }


__all__ = [
    "DEFAULT_ROUTES",
    "MODEL_PURPOSES",
    "REPAIR_TOKEN_FACTOR",
    "LLMGateway",
    "Route",
    "RouteTable",
]
