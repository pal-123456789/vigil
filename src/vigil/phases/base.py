"""Shared phase helpers.

A phase does three things: look at typed state, ask for work through ``ctx``, and return an event.
It never names a target phase (the table decides), and it never writes state directly (the patch in
its Outcome is validated against ``WRITABLE``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, ClassVar

from vigil.orchestrator import Outcome

if TYPE_CHECKING:
    from vigil.runtime import RunContext


class BasePhase:
    """Common behaviour: a phase name, and a helper to build a patch into allowed fields."""

    phase: str = "INIT"

    def ok(self, patch: dict[str, Any] | None = None, reason: str = "") -> Outcome:
        return Outcome("ok", reason, patch)

    #: Which transition event sends THIS phase to ESCALATE, per the MOD-01 §5.1 table.
    ESCALATE_EVENT: ClassVar[dict[str, str]] = {
        "INIT": "fatal",           # row 3: an invalid trigger is a failure, not an escalation
        "PLAN": "unreadable",      # row 5
        "GATHER": "over_cap",      # row 7
        "ANALYZE": "ambiguous",    # row 11
        "ACT": "unsafe",           # row 16
    }

    def escalate(self, reason: str, patch: dict[str, Any] | None = None) -> Outcome:
        """Escalate to a human.

        Two things matter here and both were wrong at first:

        * the event must be one the §5.1 table routes to ESCALATE for this phase. Returning
          ``ok`` advanced the run to the next phase while the state already said a human was
          needed, so the escalation was recorded and then ignored.
        * ``escalation`` is not writable from INIT or PLAN, so patching it there produces a patch
          the orchestrator refuses. It is written only where WRITABLE allows it; the reason always
          travels in the Outcome, and the orchestrator records it as a run reason.
        """
        from vigil.models import WRITABLE

        merged: dict[str, Any] = dict(patch or {})
        if "escalation" in WRITABLE.get(self.phase, frozenset()):  # type: ignore[arg-type]
            merged["escalation"] = reason
        return Outcome(self.ESCALATE_EVENT.get(self.phase, "unreadable"), reason, merged)

    def degraded(self, capability: str, patch: dict[str, Any] | None = None) -> Outcome:
        return Outcome("degraded", capability, patch)

    def over_cap(self, which: str) -> Outcome:
        return Outcome("over_cap", f"over_cap:{which}")

    def budget(self, which: str) -> Outcome:
        return Outcome("budget", f"budget:{which}")

    async def run(self, ctx: "RunContext") -> Outcome:  # pragma: no cover - abstract
        raise NotImplementedError
