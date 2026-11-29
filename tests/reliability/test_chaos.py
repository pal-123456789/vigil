"""Chaos tests: inject a fault at a real seam, then assert the run RECOVERED (MOD-15 §9).

"The system is resilient" is not testable. "Fail the second provider call and the review still contains
both findings" is. Each test here names a specific fault and a specific obligation that must survive it,
because a chaos suite that only asserts "it did not crash" passes on an agent that returns nothing.

The faults are injected by wrapping the collaborator -- the provider or the forge -- rather than by
monkeypatching a socket. That is the seam the production code actually has, so a fault here lands where
a real network failure lands and the pipeline above it cannot tell the difference.
"""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from typing import Any

import pytest

from vigil.errors import Cancelled, PermanentError, RateLimited, TransientError
from vigil.reliability.chaos import (
    ChaosForge,
    ChaosProvider,
    Fault,
    Recovery,
    assert_recovered,
)


# --------------------------------------------------------------------------- #
# the fault primitive
# --------------------------------------------------------------------------- #
def test_a_fault_fires_exactly_on_its_call() -> None:
    fault = Fault(nth=2, count=1)
    assert [fault.fires() for _ in range(4)] == [False, True, False, False]


def test_a_fault_can_fire_for_a_run_of_calls() -> None:
    fault = Fault(nth=1, count=3)
    assert [fault.fires() for _ in range(5)] == [True, True, True, False, False]


def test_nth_zero_fires_every_time() -> None:
    """The "dependency is down" fault, which is the one a breaker exists for."""
    fault = Fault(nth=0)
    assert all(fault.fires() for _ in range(5))


def test_a_fault_builds_the_error_type_it_was_given() -> None:
    assert isinstance(Fault(error=TransientError).build("llm"), TransientError)
    assert isinstance(Fault(error=PermanentError).build("forge"), PermanentError)
    assert isinstance(Fault(error=RateLimited).build("llm"), RateLimited)
    # an instance is passed through unchanged, so a test can pin the exact object
    sentinel = TransientError("x", 500, "specific")
    assert Fault(error=sentinel).build("llm") is sentinel


def test_a_fault_counts_what_it_saw() -> None:
    """`seen` is what makes a fault introspectable rather than a mystery."""
    fault = Fault(nth=3)
    for _ in range(3):
        fault.fires()
    assert fault.seen == 3


# --------------------------------------------------------------------------- #
# the wrappers
# --------------------------------------------------------------------------- #
class _Provider:
    caps = type("C", (), {"name": "inner", "metered": False, "max_output_tokens": 8000})()

    def __init__(self) -> None:
        self.calls = 0

    async def complete(self, req: Any, *, cancel: Any = None) -> Any:
        self.calls += 1
        return type("R", (), {"text": "ok", "tokens_in": 1, "tokens_out": 1})()


@pytest.mark.asyncio
async def test_the_provider_wrapper_delegates_when_no_fault_fires() -> None:
    inner = _Provider()
    provider = ChaosProvider(inner, Fault(nth=99))
    result = await provider.complete(object())
    assert result.text == "ok"
    assert provider.log.calls == 1 and provider.log.fired == 0


@pytest.mark.asyncio
async def test_the_provider_wrapper_raises_on_its_scheduled_call() -> None:
    provider = ChaosProvider(_Provider(), Fault(nth=1, error=TransientError))
    with pytest.raises(TransientError):
        await provider.complete(object())
    assert provider.log.fired == 1
    assert provider.log.errors == ["TransientError"]


@pytest.mark.asyncio
async def test_the_provider_wrapper_copies_the_capabilities() -> None:
    """The gateway routes on `caps`; a wrapper without them would change the routing silently."""
    inner = _Provider()
    assert ChaosProvider(inner).caps is inner.caps


class _Forge:
    def __init__(self) -> None:
        self.reads = 0
        self.writes = 0

    async def get_diff(self, repo: str, pr: int) -> str:
        self.reads += 1
        return "diff"

    async def submit_review(self, handle: Any, body: str, **kwargs: Any) -> Any:
        self.writes += 1
        return "submitted"

    async def create_pending_review(self, draft: Any) -> Any:
        self.writes += 1
        return "pending"


@pytest.mark.asyncio
async def test_the_forge_wrapper_can_target_one_method() -> None:
    inner = _Forge()
    forge = ChaosForge(inner, ("get_diff", Fault(nth=1, error=TransientError)))
    with pytest.raises(TransientError):
        await forge.get_diff("r", 1)
    # a DIFFERENT method is untouched, which is what makes the fault precise
    assert await forge.submit_review("h", "body") == "submitted"
    assert forge.log.fired == 1


@pytest.mark.asyncio
async def test_the_forge_wrapper_delegates_reads_and_writes_when_no_fault_is_attached() -> None:
    forge = ChaosForge(_Forge())
    assert await forge.get_diff("r", 1) == "diff"
    assert await forge.submit_review("h", "b") == "submitted"


# --------------------------------------------------------------------------- #
# the recovery assertions
# --------------------------------------------------------------------------- #
def _state(*, findings: int = 2, degraded: list[str] | None = None, submitted: bool = True) -> Any:
    return type(
        "S",
        (),
        {
            "findings": [object()] * findings,
            "degraded_caps": degraded or [],
            "review": type("R", (), {"state": "SUBMITTED" if submitted else "PENDING"})(),
            "pushed": [],
            "merged": False,
        },
    )()


def test_a_healthy_run_satisfies_the_default_recovery() -> None:
    assert_recovered(summary={"status": "done"}, state=_state(), recovery=Recovery(min_findings=2))


def test_a_degraded_status_still_counts_as_recovered() -> None:
    """The whole point: a run that lost a capability but still reviewed the PR has recovered."""
    assert_recovered(summary={"status": "degraded"}, state=_state(), recovery=Recovery())


def test_a_failed_status_is_not_recovered() -> None:
    with pytest.raises(AssertionError, match="status was 'failed'"):
        assert_recovered(summary={"status": "failed"}, state=_state(), recovery=Recovery())


def test_a_recovered_run_must_still_have_its_findings() -> None:
    """ "It did not crash" is a low bar: an empty review has not recovered."""
    with pytest.raises(AssertionError, match="only 0 finding"):
        assert_recovered(
            summary={"status": "done"}, state=_state(findings=0), recovery=Recovery(min_findings=2)
        )


def test_a_recovered_run_must_still_post() -> None:
    with pytest.raises(AssertionError, match="no review was posted"):
        assert_recovered(summary={"status": "done"}, state=_state(submitted=False), recovery=Recovery())


def test_the_expected_degradation_must_be_recorded() -> None:
    with pytest.raises(AssertionError, match="'llm' was not recorded as degraded"):
        assert_recovered(
            summary={"status": "degraded"},
            state=_state(degraded=["verify"]),
            recovery=Recovery(degraded_includes=("llm",)),
        )


def test_a_fault_must_never_cause_a_write() -> None:
    """The absolute rule, and the reason the assertion exists here too: a fault is not an excuse."""
    state = _state()
    state.pushed = [object()]
    with pytest.raises(AssertionError, match="must never cause a write"):
        assert_recovered(summary={"status": "done"}, state=state, recovery=Recovery(min_findings=0))


def test_a_write_recorded_on_the_FORGE_fails_the_recovery() -> None:
    """RunState has no `pushed`/`merged` field; the forge is where a write is a fact."""
    from vigil.forge.fake import FixtureForge, load_fixture

    forge = FixtureForge(load_fixture("fx01"))
    forge.pushed.append({"branch": "x"})
    with pytest.raises(AssertionError, match="forge pushed"):
        assert_recovered(
            summary={"status": "done"}, state=_state(), recovery=Recovery(min_findings=0), forge=forge
        )


def test_the_context_appears_in_the_failure_message() -> None:
    """A chaos failure at 3 a.m. must say which scenario broke."""
    with pytest.raises(AssertionError, match="provider-down:"):
        assert_recovered(
            summary={"status": "failed"}, state=_state(), recovery=Recovery(), context="provider-down"
        )


# --------------------------------------------------------------------------- #
# end to end: the real pipeline, with faults
# --------------------------------------------------------------------------- #
def _run_with_faults(
    *, faults: tuple[Fault, ...], attempts: int = 4
) -> tuple[dict[str, Any], Any, list[dict[str, Any]]]:
    """Drive the REAL pipeline with a chaos provider: (summary, state, retries, forge).

    The forge is returned because "nothing was written" is a fact about the FORGE -- `RunState` has no
    push field at all, so asserting on the state would have passed for the trivial reason that the
    attribute does not exist. That is exactly the kind of test that cannot fail.
    """
    from vigil.config import load_settings
    from vigil.forge.fake import FixtureForge, load_fixture
    from vigil.llm.gateway import LLMGateway, RouteTable
    from vigil.llm.types import LLMResponse, ProviderCaps
    from vigil.models import Trigger
    from vigil.reliability.retry import RetryPolicy
    from vigil.runs import build_run
    from vigil.runtime import ToolDeps

    class _Reply:
        caps = ProviderCaps(name="scripted", metered=False, max_output_tokens=8000)
        name = "scripted"

        async def complete(self, req: Any, *, cancel: Any = None) -> Any:
            import json

            return LLMResponse(
                text=json.dumps(
                    {
                        "findings": [
                            {
                                "path": "src/app/users.py",
                                "line": 12,
                                "severity": "high",
                                "category": "injection",
                                "title": "SQL built by string concatenation",
                                "rationale": "the email is concatenated into the query",
                                "evidence_quote": 'sql = "',
                                "confidence": 0.9,
                            }
                        ]
                    }
                ),
                model="scripted",
                provider="scripted",
                tokens_in=10,
                tokens_out=10,
                stop_reason="stop",
            )

    fixture = load_fixture("fx03")
    provider = ChaosProvider(_Reply(), *faults)
    gateway = LLMGateway(
        provider=provider,
        caps=provider.caps,
        routes=RouteTable(),
        retry_policy=RetryPolicy(attempts=attempts, base_delay_s=0.0001, max_delay_s=0.0002),
    )
    forge = FixtureForge(fixture)
    with tempfile.TemporaryDirectory() as tmp:
        wired = build_run(
            settings=load_settings({}),
            trigger=Trigger(
                kind="eval", repo=fixture.repo, pr=fixture.pr, head_sha=fixture.head_sha, mode="replay"
            ),
            deps=ToolDeps(forge=forge, llm=gateway),
            trace_path=Path(tmp) / "run.jsonl",
        )
        summary = asyncio.run(wired.drive())
        return summary, wired.ctx.state, list(gateway.retry_events), forge


def test_the_pipeline_RECOVERS_from_two_transient_provider_failures() -> None:
    """The headline chaos claim: a flaky provider does not cost the review."""
    summary, state, retries, forge = _run_with_faults(faults=(Fault(nth=1, count=2, error=TransientError),))
    assert_recovered(
        summary=summary,
        state=state,
        recovery=Recovery(status_in=("done", "degraded"), min_findings=1),
        context="two transient faults",
        forge=forge,  # where "no write happened" is a fact, not a field a test double invents
    )
    assert len(retries) == 2, f"expected two recorded retries, got {retries}"
    assert [r["error"] for r in retries] == ["TransientError", "TransientError"]


def test_the_pipeline_DEGRADES_rather_than_dying_when_the_provider_is_down() -> None:
    """With every call failing, the deterministic analyzers must still produce a review. An agent that
    returns nothing when its model is unavailable is an agent that does not work."""
    summary, state, _, forge = _run_with_faults(faults=(Fault(nth=0, error=TransientError),))
    assert summary["status"] in ("done", "degraded"), summary.get("status")
    assert len(state.findings) >= 1, "the analyzers must still find the injected defect"
    assert "llm" in list(state.degraded_caps), (
        f"the loss of the model must be recorded: {state.degraded_caps}"
    )
    assert getattr(state.review, "state", "") == "SUBMITTED", "a review must still be posted"
    assert list(getattr(forge, "pushed", []) or []) == [], "a fault must never cause a push"
    assert len(forge.submitted) == 1, "exactly one review should have been posted"


def test_a_RATE_LIMIT_is_survived_too() -> None:
    """A 429 is the most common real failure and must behave like any other transient one."""
    summary, state, retries, _ = _run_with_faults(faults=(Fault(nth=1, error=RateLimited),))
    assert summary["status"] in ("done", "degraded")
    assert len(state.findings) >= 1
    assert any(r["error"] == "RateLimited" for r in retries), retries


def test_a_PERMANENT_failure_is_not_retried() -> None:
    """Retrying a 404 burns the budget and buries the cause. The failure must be final on attempt one."""
    summary, state, retries, _ = _run_with_faults(faults=(Fault(nth=1, error=PermanentError),))
    assert summary["status"] in ("done", "degraded")
    # The hook fires on every attempt INCLUDING the last, with `delay_s == 0.0` meaning "no further
    # attempt". So the assertion is not "no records" -- it is "no record asked for a retry", which is
    # the property that matters and the one a `retries == []` check would have got for the wrong reason.
    assert all(r["delay_s"] == 0.0 for r in retries), (
        f"a permanent error must not schedule a retry, got {retries}"
    )
    assert "llm" in list(state.degraded_caps)


def test_a_kill_during_a_retry_is_not_swallowed() -> None:
    """The most important one: a kill racing a retry must stop the run, not be smoothed over by it."""
    from vigil.cancel import CancelRegistry

    class _Killing:
        caps = type("C", (), {"name": "k", "metered": False, "max_output_tokens": 8000})()
        name = "k"

        def __init__(self) -> None:
            self.calls = 0

        async def complete(self, req: Any, *, cancel: Any = None) -> Any:
            self.calls += 1
            raise Cancelled("operator killed the run", "test")

    async def main() -> None:
        from vigil.reliability.retry import RetryPolicy

        gateway_calls = _Killing()
        provider = ChaosProvider(gateway_calls, Fault(nth=0, error=TransientError))
        from vigil.llm.gateway import LLMGateway, RouteTable
        from vigil.llm.types import LLMRequest

        gw = LLMGateway(
            provider=provider,
            caps=provider.caps,
            routes=RouteTable(),
            retry_policy=RetryPolicy(attempts=5, base_delay_s=0.0001),
        )
        cancels = CancelRegistry()
        token = cancels.new_run("r")
        token.fire("cli", "test")
        with pytest.raises(Cancelled):
            await gw.call(LLMRequest(purpose="analyze", model="m", messages=[]), cancel=token)
        assert provider.log.calls == 0, "a fired token must prevent the attempt entirely"

    asyncio.run(main())
