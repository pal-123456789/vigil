"""The run state machine (MOD-01 §5.1).

Linear with exits: no phase is entered twice, so a run makes at most 9 transitions and
termination holds by construction. A phase handler never names a target phase -- it returns a
:data:`TransitionEvent` and the table decides. Any pair missing from the table is an
:class:`~vigil.errors.InvariantViolation`, which the orchestrator turns into ``failed``.
"""

from __future__ import annotations

from typing import Final, Literal

from vigil.errors import InvariantViolation
from vigil.models import Phase, RunState

#: The events a phase may return. ``cancel`` and ``fatal`` are handled before the table.
TransitionEvent = Literal[
    "ok",
    "degraded",
    "over_cap",
    "head_moved",
    "ambiguous",
    "unreadable",
    "approval_pending",
    "unsafe",
    "budget",
    "cancel",
    "fatal",
]

TERMINAL: Final[frozenset[str]] = frozenset({"DONE", "ABORTED"})

#: MOD-01 §5.1, rows 1-24 verbatim. Guards are enforced in :func:`next_phase` and in the phases.
TRANSITIONS: Final[dict[tuple[Phase, TransitionEvent], Phase]] = {
    # INIT
    ("INIT", "ok"): "PLAN",
    ("INIT", "head_moved"): "ABORTED",
    ("INIT", "fatal"): "ABORTED",
    # PLAN
    ("PLAN", "ok"): "GATHER",
    ("PLAN", "unreadable"): "ESCALATE",
    ("PLAN", "budget"): "ESCALATE",
    # GATHER
    ("GATHER", "ok"): "ANALYZE",
    ("GATHER", "over_cap"): "ESCALATE",
    ("GATHER", "head_moved"): "ABORTED",
    ("GATHER", "budget"): "ESCALATE",
    # ANALYZE
    ("ANALYZE", "ok"): "VERIFY",
    ("ANALYZE", "degraded"): "VERIFY",
    ("ANALYZE", "ambiguous"): "ESCALATE",
    ("ANALYZE", "budget"): "SUMMARIZE",
    # VERIFY
    ("VERIFY", "ok"): "ACT",
    ("VERIFY", "degraded"): "ACT",
    ("VERIFY", "budget"): "SUMMARIZE",
    # ACT
    ("ACT", "ok"): "SUMMARIZE",
    ("ACT", "approval_pending"): "SUMMARIZE",
    ("ACT", "unsafe"): "ESCALATE",
    ("ACT", "head_moved"): "ABORTED",
    ("ACT", "budget"): "SUMMARIZE",
    # SUMMARIZE / ESCALATE
    ("SUMMARIZE", "ok"): "DONE",
    ("SUMMARIZE", "budget"): "DONE",
    ("ESCALATE", "ok"): "DONE",
    ("ESCALATE", "budget"): "DONE",
}

#: Rows 23-24: any non-terminal phase may abort on cancel or fatal.
CANCEL_FATAL_FROM: Final[frozenset[str]] = frozenset(
    {"INIT", "PLAN", "GATHER", "ANALYZE", "VERIFY", "ACT", "SUMMARIZE", "ESCALATE"}
)


def next_phase(state: RunState, frm: Phase, ev: TransitionEvent) -> Phase:
    """Resolve ``(frm, ev)`` to the next phase, enforcing I5 and I1.

    Raises :class:`InvariantViolation` for a terminal source, an unknown pair, a revisit, or an
    entry into ACT without VERIFY having completed.
    """
    if frm in TERMINAL:
        raise InvariantViolation("I5", f"transition out of terminal {frm}")
    if ev in ("cancel", "fatal"):
        if frm not in CANCEL_FATAL_FROM:
            raise InvariantViolation("table", f"no cancel/fatal transition from {frm}")
        return "ABORTED"
    to = TRANSITIONS.get((frm, ev))
    if to is None:
        raise InvariantViolation("table", f"no transition {frm} --{ev}-->")
    if to in state.visited and to not in TERMINAL:
        raise InvariantViolation("I5", f"revisit {to}")
    # I8: SUMMARIZE and ESCALATE are each entered at most once and never chained into each other.
    if to in ("SUMMARIZE", "ESCALATE") and to in state.visited:
        raise InvariantViolation("I8", f"{to} re-entered")
    if to == "ACT" and not (state.verify_done or state.verify_skipped):
        raise InvariantViolation("I1", "ACT without VERIFY")
    return to


def derive_status(state: RunState) -> str:
    """Map the terminal phase plus accumulated flags to a :data:`RunStatus` (MOD-01 §5.8).

    The terminal PHASE is part of the answer. This used to read only the flags, so a run that ended
    in ABORTED -- killed by an operator, or stopped because the head moved -- reported ``done``: the
    kill switch worked and the summary, the commit status and the dashboard then said the review had
    completed. ``aborted`` is already a :data:`RunStatus` and a valid store status.
    """
    if state.escalation:
        return "needs_human"
    if state.fatal:
        return "failed"
    if state.phase == "ABORTED" or (state.visited and state.visited[-1] == "ABORTED"):
        return "aborted"
    if state.partial:
        return "degraded"
    return "done"


__all__ = ["CANCEL_FATAL_FROM", "TERMINAL", "TRANSITIONS", "TransitionEvent", "derive_status", "next_phase"]
