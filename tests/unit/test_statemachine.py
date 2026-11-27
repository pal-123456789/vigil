"""MOD-01 §5.1 state machine tests (T-01-19 table-driven, T-01-21 property, T-01-22 I1)."""

from __future__ import annotations

import random

import pytest

from vigil.errors import InvariantViolation
from vigil.models import (
    ORCHESTRATOR_ONLY,
    WRITABLE,
    Phase,
    RunState,
)
from vigil.statemachine import TERMINAL, TRANSITIONS, derive_status, next_phase

NON_TERMINAL: tuple[Phase, ...] = (
    "INIT",
    "PLAN",
    "GATHER",
    "ANALYZE",
    "VERIFY",
    "ACT",
    "SUMMARIZE",
    "ESCALATE",
)


def test_table_expands_to_26_entries() -> None:
    """MOD-01 §5.1 numbers 24 rows; three are groups, so the table holds 26 entries."""
    assert len(TRANSITIONS) == 26


def test_no_summarize_escalate_chaining() -> None:
    """I8: SUMMARIZE and ESCALATE are never chained into each other."""
    assert ("SUMMARIZE", "ambiguous") not in TRANSITIONS
    assert ("ESCALATE", "unreadable") not in TRANSITIONS
    assert ("SUMMARIZE", "unreadable") not in TRANSITIONS
    assert ("ESCALATE", "ambiguous") not in TRANSITIONS


@pytest.mark.parametrize("phase", NON_TERMINAL)
def test_cancel_and_fatal_abort_from_every_non_terminal_phase(phase: Phase) -> None:
    """Rows 23-24."""
    assert next_phase(RunState(verify_done=True), phase, "cancel") == "ABORTED"
    assert next_phase(RunState(verify_done=True), phase, "fatal") == "ABORTED"


@pytest.mark.parametrize("phase", NON_TERMINAL)
def test_every_phase_has_an_exit(phase: Phase) -> None:
    assert any(fp == phase for fp, _ in TRANSITIONS), f"{phase} is a dead end"


def test_terminal_has_no_exit() -> None:
    """I5."""
    for terminal in ("DONE", "ABORTED"):
        with pytest.raises(InvariantViolation) as exc:
            next_phase(RunState(phase=terminal), terminal, "ok")  # type: ignore[arg-type]
        assert exc.value.invariant == "I5"


def test_no_phase_is_visited_twice() -> None:
    """I5."""
    with pytest.raises(InvariantViolation) as exc:
        next_phase(RunState(visited=["PLAN"]), "INIT", "ok")
    assert exc.value.invariant == "I5"


def test_unknown_pair_raises_table_violation() -> None:
    with pytest.raises(InvariantViolation) as exc:
        next_phase(RunState(), "INIT", "ambiguous")
    assert exc.value.invariant == "table"


def test_act_requires_verify() -> None:
    """I1 / T-01-22: VERIFY returning ok without setting verify_done must not reach ACT."""
    st = RunState(visited=["INIT", "PLAN", "GATHER", "ANALYZE", "VERIFY"], phase="VERIFY")
    with pytest.raises(InvariantViolation) as exc:
        next_phase(st, "VERIFY", "ok")
    assert exc.value.invariant == "I1"


def test_verify_skipped_also_permits_act() -> None:
    """Row 13: a degraded VERIFY sets verify_skipped, which still satisfies I1."""
    assert next_phase(RunState(verify_skipped=True), "VERIFY", "degraded") == "ACT"


def test_happy_path_is_exactly_eight_transitions() -> None:
    st = RunState()
    path: list[str] = [st.phase]
    while path[-1] not in TERMINAL:
        if path[-1] == "VERIFY":
            st = st.model_copy(update={"verify_done": True})
        nxt = next_phase(st, path[-1], "ok")  # type: ignore[arg-type]
        st = st.model_copy(update={"visited": [*st.visited, nxt], "phase": nxt})
        path.append(nxt)
    assert path == ["INIT", "PLAN", "GATHER", "ANALYZE", "VERIFY", "ACT", "SUMMARIZE", "DONE"]


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ({"escalation": "over_cap:files"}, "needs_human"),
        ({"fatal": True}, "failed"),
        ({"partial": True}, "degraded"),
        ({}, "done"),
    ],
)
def test_derive_status(state: dict[str, object], expected: str) -> None:
    assert derive_status(RunState(**state)) == expected  # type: ignore[arg-type]


def test_runstate_fields_are_writable_or_orchestrator_only() -> None:
    """T-01-37 / MOD-01 §4.2.R rule 1."""
    fields = set(RunState.model_fields)
    writable = set().union(*WRITABLE.values())
    uncovered = fields - writable - ORCHESTRATOR_ONLY
    assert not uncovered, f"RunState fields in no WRITABLE set: {sorted(uncovered)}"


def test_green_patch_digest_is_never_phase_writable() -> None:
    """MOD-01 §4.2.R rule 3: only RunContext.mark_green writes it."""
    assert not any("green_patch_digest" in fields for fields in WRITABLE.values())


def test_property_seeded_random_walks_terminate_within_the_bound() -> None:
    """T-01-21: 5 000 seeded walks, always within the 9-transition bound.

    A purely uniform random event choice is a useless driver: most (phase, event) pairs are
    illegal, so the walk dies in INIT and never exercises ACT (measured: 0 ACT entries in 5 000
    walks). This walker instead *drives* the run -- advancing via ``ok`` most of the time -- and
    injects errors at a fixed rate, so the bound and the I1 guard are tested over full-length
    paths. ``steps == 7`` is a complete happy run: INIT, PLAN, GATHER, ANALYZE, VERIFY, ACT,
    SUMMARIZE, DONE is eight phases reached by seven transitions.
    """
    rng = random.Random(1)
    all_events = [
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
    p_error, p_abort = 0.05, 0.02
    terminated = refused = act_reached = 0
    longest = 0
    for _ in range(5000):
        st = RunState()
        phase: str = "INIT"
        steps = 0
        while phase not in TERMINAL:
            assert steps <= 9, "exceeded the 9-transition design bound"
            if rng.random() < p_error:
                ev = rng.choice(all_events)  # may be illegal -> the refusal path
            elif rng.random() < p_abort:
                ev = rng.choice(["cancel", "fatal"])  # a deliberate early abort
            else:
                ev = "ok"  # advance
            if phase == "VERIFY":  # the phase side effect precedes the transition
                st = st.model_copy(update={"verify_done": True})
            try:
                nxt = next_phase(st, phase, ev)  # type: ignore[arg-type]
            except InvariantViolation:
                refused += 1  # the orchestrator marks the run failed
                break
            if nxt == "ACT":
                assert st.verify_done or st.verify_skipped
            st = st.model_copy(update={"visited": [*st.visited, nxt], "phase": nxt})
            phase = nxt
            steps += 1
        if phase in TERMINAL:
            terminated += 1
            assert len(st.visited) == len(set(st.visited)), st.visited
            if "ACT" in st.visited:
                act_reached += 1
            longest = max(longest, steps)

    assert terminated + refused == 5000
    assert longest <= 9, longest
    # the driver must actually reach a complete run, or the assertions above prove nothing
    assert act_reached > 1000, f"walker barely reached ACT ({act_reached})"
    assert longest == 7, f"expected full-length runs, longest was {longest}"
