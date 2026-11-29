"""Fault injection, and the recovery it is supposed to prove (MOD-15 §9).

"The system is resilient" is not a testable statement. What is testable is: **inject this specific
failure at this specific seam, and assert this specific outcome still holds.** This module provides the
first half -- deterministic faults at real seams -- and the assertion helpers for the second half.

Two rules, both learned from the ways this kind of harness usually becomes useless:

* **A fault is deterministic and counted, never random.** A chaos harness that fails "sometimes" produces
  a suite that fails sometimes, and the team turns it off. Every fault here is "fail the Nth call" or
  "fail calls in this range", so a failure is reproducible by construction.
* **The assertion is about RECOVERY, not survival.** "It did not crash" is a low bar; a run that returns
  an empty review has not recovered. The assertions here check that the run still produced the findings
  it should, still posted a review, and recorded why it was degraded.

The faults are injected by WRAPPING the collaborator, because that is the seam the production code
already has: the orchestrator holds a provider and a forge, not a socket.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

from vigil.errors import Cancelled, PermanentError, RateLimited, TransientError


@dataclass
class Fault:
    """One injected failure: which call, and what it raises."""

    #: 1-based index of the call that fails. 0 means "every call".
    nth: int = 1
    #: How many consecutive calls fail, starting at `nth`.
    count: int = 1
    #: The exception to raise. A type is instantiated with the dependency name.
    error: BaseException | type[BaseException] = TransientError
    #: How many calls have been observed, so the fault can be introspected by a test.
    seen: int = 0

    def fires(self) -> bool:
        """Whether THIS call should fail."""
        self.seen += 1
        if self.nth == 0:
            return True
        return self.nth <= self.seen < self.nth + self.count

    def build(self, dep: str) -> BaseException:
        """The exception instance for this fault."""
        if isinstance(self.error, BaseException):
            return self.error
        klass = self.error
        try:
            if klass is RateLimited:
                return klass(dep, primary=True, retry_after_s=0.01)
            if issubclass(klass, PermanentError):
                return klass(dep, 404, "injected permanent failure")
            return klass(dep, 503, "injected fault")
        except TypeError:  # pragma: no cover - a custom exception with another signature
            return klass("injected fault")


@dataclass
class ChaosLog:
    """Every call observed, and every fault fired. The evidence a fault test is built on."""

    calls: int = 0
    fired: int = 0
    errors: list[str] = field(default_factory=list)

    def record_call(self) -> None:
        self.calls += 1

    def record_fault(self, error: BaseException) -> None:
        self.fired += 1
        self.errors.append(type(error).__name__)

    def as_dict(self) -> dict[str, Any]:
        return {"calls": self.calls, "fired": self.fired, "errors": list(self.errors)}


class ChaosProvider:
    """An LLM provider that fails on schedule, delegating otherwise.

    Wraps a real provider so the failure lands exactly where a network failure would: at `complete`. The
    pipeline above it cannot tell the difference, which is the point -- a fault injected anywhere else
    would be testing a scenario that never happens.
    """

    def __init__(self, inner: Any, *faults: Fault) -> None:
        self.inner = inner
        self.faults = list(faults)
        self.log = ChaosLog()
        #: Mirrors the inner provider's capabilities, because the gateway routes on them.
        self.caps = inner.caps
        self.name = getattr(inner, "name", "chaos")

    async def complete(self, req: Any, *, cancel: Any = None) -> Any:
        self.log.record_call()
        for fault in self.faults:
            if fault.fires():
                error = fault.build("llm")
                self.log.record_fault(error)
                raise error
        return await self.inner.complete(req, cancel=cancel)


class ChaosForge:
    """A forge that fails selected calls, delegating everything else.

    Reads are the interesting seam for a forge: a failed `get_diff` is what a flaky API looks like, and
    the run must classify it rather than crash.
    """

    def __init__(self, inner: Any, *faults: tuple[str, Fault]) -> None:
        self.inner = inner
        self.faults: dict[str, list[Fault]] = {}
        for method, fault in faults:
            self.faults.setdefault(method, []).append(fault)
        self.log = ChaosLog()

    def __getattr__(self, name: str) -> Any:
        """Wrap every callable method, so a fault can be attached to any of them by name."""
        target = getattr(self.inner, name)
        if not callable(target):
            return target

        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            self.log.record_call()
            for fault in self.faults.get(name, []):
                if fault.fires():
                    error = fault.build(name)
                    self.log.record_fault(error)
                    raise error
            result = target(*args, **kwargs)
            if asyncio.iscoroutine(result):
                return await result
            return result

        return wrapper


# --------------------------------------------------------------------------- #
# the recovery assertions
# --------------------------------------------------------------------------- #
@dataclass
class Recovery:
    """What a run must still be true of, after a fault."""

    #: The run must reach one of these statuses.
    status_in: tuple[str, ...] = ("done", "degraded")
    #: At least this many findings must still be produced.
    min_findings: int = 0
    #: The review must have been posted.
    review_posted: bool = True
    #: These capabilities must be recorded as degraded.
    degraded_includes: tuple[str, ...] = ()
    #: Nothing may have been pushed or merged, ever.
    no_writes: bool = True


def assert_recovered(
    *,
    summary: dict[str, Any],
    state: Any,
    recovery: Recovery,
    context: str = "",
    forge: Any = None,
) -> None:
    """Assert that a run came through a fault with its obligations intact.

    ``forge`` is where "nothing was written" is a FACT: ``RunState`` has no ``pushed`` or ``merged``
    field, so the state-only check below can only ever see what a test double invents. Pass the forge
    the run used, and its recorded pushes and merge attempts are checked too.

    Every assertion names the OBSERVED value, so a failure says what happened rather than only that an
    expectation was missed. A chaos test whose failure message is "assert False" helps nobody at 3 a.m.
    """
    prefix = f"{context}: " if context else ""
    status = str(summary.get("status", ""))
    findings = len(getattr(state, "findings", []) or [])
    degraded = list(getattr(state, "degraded_caps", []) or [])
    review_state = getattr(getattr(state, "review", None), "state", "")

    assert status in recovery.status_in, (
        f"{prefix}status was {status!r}, expected one of {recovery.status_in}"
    )
    assert findings >= recovery.min_findings, (
        f"{prefix}only {findings} finding(s) survived the fault, expected at least {recovery.min_findings}"
    )
    if recovery.review_posted:
        assert review_state == "SUBMITTED", f"{prefix}no review was posted (review state {review_state!r})"
    for cap in recovery.degraded_includes:
        assert cap in degraded, (
            f"{prefix}capability {cap!r} was not recorded as degraded; recorded: {degraded}"
        )
    if recovery.no_writes:
        pushed = list(getattr(state, "pushed", []) or [])
        assert not pushed and not getattr(state, "merged", False), (
            f"{prefix}a fault must never cause a write: pushed={pushed}"
        )
        if forge is not None:
            forge_pushed = list(getattr(forge, "pushed", []) or [])
            names = list(forge.names()) if callable(getattr(forge, "names", None)) else []
            forbidden = [n for n in names if n in ("push_commit", "merge_pr", "approve", "open_pr")]
            assert not forge_pushed and not forbidden, (
                f"{prefix}a fault must never cause a write: forge pushed={forge_pushed} calls={forbidden}"
            )


__all__ = [
    "Cancelled",
    "ChaosForge",
    "ChaosLog",
    "ChaosProvider",
    "Fault",
    "Recovery",
    "assert_recovered",
]
