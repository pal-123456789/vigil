"""Deciding whether an effect may be retried (MOD-15 §5.6).

This is the question a resumed run has to answer, and getting it wrong is how an agent posts the same
review twice. The information available is deliberately asymmetric:

* the **ledger** is authoritative where it has a row. A `done` effect must never run again, and the
  store already refuses to rewrite a `done` row with a different payload.
* the **remote marker** is a hint, not a fact. In this project the marker lives in the review body and
  is only visible if the write actually landed -- which is exactly the case the ledger cannot see,
  because the crash happened after the remote call and before the local record.

So the verdicts are ordered by what they let the caller do, and the two UNKNOWN-ish states are
different: `MAY_RETRY` means the ledger is sure, and `MUST_RECONCILE` means nothing is recorded and the
caller must go and look before acting. Collapsing those two into one "go ahead" is the bug this module
exists to prevent.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class Verdict(StrEnum):
    """What a resuming run may do with one effect."""

    #: The ledger says done. Do not run it again.
    ALREADY_DONE = "already_done"
    #: The ledger has no row, so nothing was recorded: safe to run.
    MAY_RETRY = "may_retry"
    #: A different payload was recorded for this key. Never silently overwrite.
    CONFLICT = "conflict"
    #: The ledger says pending, or says nothing while a marker suggests the write landed. Go and LOOK.
    MUST_RECONCILE = "must_reconcile"
    #: A previous attempt recorded a failure. Retrying is allowed and expected.
    MAY_RETRY_AFTER_FAILURE = "may_retry_after_failure"


#: Verdicts that permit running the handler.
RETRYABLE: frozenset[Verdict] = frozenset({Verdict.MAY_RETRY, Verdict.MAY_RETRY_AFTER_FAILURE})


@dataclass(frozen=True)
class Decision:
    """A verdict with the evidence behind it, because "why" is what a human audits."""

    verdict: Verdict
    reason: str
    remote_ref: str = ""
    attempts: int = 0

    @property
    def may_run(self) -> bool:
        return self.verdict in RETRYABLE

    def as_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict.value,
            "may_run": self.may_run,
            "reason": self.reason,
            "remote_ref": self.remote_ref,
            "attempts": self.attempts,
        }


def decide(
    *,
    ledger_state: Any = None,
    marker_seen: bool = False,
    marker_ref: str = "",
    expected_digest: str = "",
) -> Decision:
    """Decide whether an effect may be retried, from the ledger and the remote marker.

    Pure and synchronous: it takes the two facts rather than fetching them, so the rule is unit-testable
    and the caller keeps the I/O. The order matters --

    1. a ledger row decides first, because it is authoritative;
    2. a `done` row wins over everything;
    3. `pending` means the write was STARTED and its outcome is unknown: reconcile, never retry;
    4. no row but a marker means the remote write probably landed: reconcile;
    5. no row and no marker means nothing happened: retry.
    """
    status = str(getattr(ledger_state, "status", "") or "").lower()

    if status == "done":
        recorded = str(getattr(ledger_state, "args_digest", "") or "")
        if expected_digest and recorded and recorded != expected_digest:
            # The key matched but the payload did not. The store raises on this too; catching it here
            # means a caller learns to reconcile rather than crashing on an exception.
            return Decision(
                Verdict.CONFLICT,
                f"a done effect for this key has a different payload "
                f"(recorded {recorded[:12]}..., expected {expected_digest[:12]}...)",
                remote_ref=str(getattr(ledger_state, "remote_ref", "") or ""),
            )
        return Decision(
            Verdict.ALREADY_DONE,
            "the ledger records this effect as done",
            remote_ref=str(getattr(ledger_state, "remote_ref", "") or ""),
            attempts=int(getattr(ledger_state, "attempts", 0) or 0),
        )

    if status == "pending":
        # The dangerous state. The write was begun and the process died before recording the outcome,
        # so it may or may not have landed. Retrying here is how a review gets posted twice.
        return Decision(
            Verdict.MUST_RECONCILE,
            "the ledger records this effect as pending: it was started and its outcome was never "
            "recorded, so it must be checked remotely before it is run again",
            attempts=int(getattr(ledger_state, "attempts", 0) or 0),
        )

    if status == "failed":
        return Decision(
            Verdict.MAY_RETRY_AFTER_FAILURE,
            f"a previous attempt failed ({getattr(ledger_state, 'reason', '') or 'no reason recorded'})",
            attempts=int(getattr(ledger_state, "attempts", 0) or 0),
        )

    if marker_seen:
        # No row at all, but the remote side shows our marker. The local record was lost; the remote
        # effect was not. Adopting it is the correct move and is what `resume` does with this verdict.
        return Decision(
            Verdict.MUST_RECONCILE,
            "no ledger row, but the remote marker is present: the write landed and its local record was lost",
            remote_ref=marker_ref,
        )

    if status:
        # A status we do not recognise. Falling through to MAY_RETRY would make every future status
        # silently retryable, and the cost of being wrong here is a duplicated write rather than a
        # delayed one -- so an unknown status is reconciled, not retried.
        return Decision(
            Verdict.MUST_RECONCILE,
            f"the ledger reports {status!r}, which this version does not recognise; treating it as "
            "unproven rather than retryable",
            attempts=int(getattr(ledger_state, "attempts", 0) or 0),
        )

    return Decision(Verdict.MAY_RETRY, "no ledger row and no remote marker: nothing was recorded")


def in_doubt(states: list[Any]) -> list[Any]:
    """The effects a run left in doubt, so a resume knows exactly what to check.

    A `pending` row is in doubt by definition. A `done` row is not, and a `failed` row is simply
    retryable -- counting either of those as in-doubt would make the report cry wolf.
    """
    return [s for s in states if str(getattr(s, "status", "")).lower() == "pending"]


def summarize(states: list[Any]) -> dict[str, int]:
    """Counts by status, for the trace. Sorted keys, so the trace stays deterministic."""
    out: dict[str, int] = {}
    for state in states:
        key = str(getattr(state, "status", "unknown") or "unknown").lower()
        out[key] = out.get(key, 0) + 1
    return dict(sorted(out.items()))


__all__ = ["RETRYABLE", "Decision", "Verdict", "decide", "in_doubt", "summarize"]
