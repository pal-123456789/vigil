"""Commit-status tests (MOD-04 F12a).

The status is what a human watching the pull request sees, so the failures worth guarding are about
what it SAYS rather than whether it works: a badge that claims success for a run that found three
critical bugs, or that hides that the tests were never run, is worse than no badge at all.
"""

from __future__ import annotations

import pytest

from vigil.forge.checkrun import (
    PHASE_LABEL,
    STATUS_STATES,
    CheckRun,
    describe_outcome,
    describe_phase,
    publish,
)


# --------------------------------------------------------------------------- #
# the in-flight status
# --------------------------------------------------------------------------- #
def test_a_phase_reports_pending_not_success() -> None:
    """A run in flight has not succeeded at anything, and an early success makes the badge lie for the
    whole length of the run."""
    run = describe_phase("VERIFY")
    assert run.state == "pending"
    assert "tests" in run.description


def test_every_phase_has_a_human_label() -> None:
    """An unlabelled phase would show `vigil: unknown` to a reviewer."""
    for phase in ("INIT", "PLAN", "GATHER", "ANALYZE", "VERIFY", "ACT", "SUMMARIZE", "DONE"):
        assert phase in PHASE_LABEL, f"{phase} has no label"
        assert PHASE_LABEL[phase] != phase.lower(), f"{phase} label is just the phase name"


def test_findings_so_far_appear_while_running() -> None:
    """ "3 finding(s) so far" is the most useful thing a badge can say mid-run."""
    assert "3 finding(s)" in describe_phase("ANALYZE", findings=3).description
    assert "finding" not in describe_phase("ANALYZE", findings=0).description


def test_an_unknown_phase_does_not_crash() -> None:
    assert describe_phase("SOMETHING_NEW").state == "pending"


# --------------------------------------------------------------------------- #
# the conclusion
# --------------------------------------------------------------------------- #
def test_a_completed_run_with_findings_is_a_success() -> None:
    """The conclusion says whether the AGENT worked, not whether the code is good. Three critical bugs
    found by a run that completed correctly is a success for the agent."""
    run = describe_outcome(status="done", findings=3, degraded=[], review_posted=True)
    assert run.state == "success"
    assert "3 finding(s)" in run.description


def test_a_clean_run_is_a_success_with_zero_findings() -> None:
    run = describe_outcome(status="done", findings=0, degraded=[], review_posted=True)
    assert run.state == "success"
    assert "0 finding(s)" in run.description


def test_a_degraded_run_SAYS_what_was_degraded() -> None:
    """A reader who sees "passed" must also see that the tests were never run. Hiding that in the trace
    is how a badge becomes a lie of omission."""
    run = describe_outcome(status="degraded", findings=2, degraded=["verify"], review_posted=True)
    assert "degraded: verify" in run.description


def test_multiple_degradations_are_listed_in_a_stable_order() -> None:
    a = describe_outcome(status="degraded", findings=0, degraded=["verify", "llm"], review_posted=True)
    b = describe_outcome(status="degraded", findings=0, degraded=["llm", "verify"], review_posted=True)
    assert a.description == b.description, "sorted, so the badge does not flicker between runs"


def test_no_review_posted_is_an_error_not_a_success() -> None:
    run = describe_outcome(status="done", findings=0, degraded=[], review_posted=False)
    assert run.state == "error"
    assert "no review posted" in run.description


def test_a_run_that_could_not_finish_is_an_error() -> None:
    run = describe_outcome(status="failed", findings=0, degraded=[], review_posted=False)
    assert run.state == "error"
    assert "could not finish" in run.description


def test_the_description_stays_within_the_forge_limit() -> None:
    """GitHub truncates at 140. Sending more is asking it to truncate mid-word."""
    run = describe_outcome(
        status="degraded", findings=10, degraded=["verify", "llm", "sandbox", "trace"], review_posted=True
    )
    assert len(run.description) <= 140
    assert len(CheckRun(state="success", description="x" * 400).as_dict()["description"]) <= 140


def test_an_unknown_state_cannot_be_constructed() -> None:
    """A typo must not reach the forge as a status GitHub does not understand."""
    with pytest.raises(ValueError):
        CheckRun(state="green", description="x")
    for state in STATUS_STATES:
        CheckRun(state=state, description="x")


# --------------------------------------------------------------------------- #
# publication
# --------------------------------------------------------------------------- #
class _Forge:
    def __init__(self, *, raises: BaseException | None = None) -> None:
        self.calls: list[tuple[str, str, CheckRun]] = []
        self.raises = raises

    async def upsert_check_run(self, repo: str, sha: str, run: CheckRun) -> str:
        if self.raises is not None:
            raise self.raises
        self.calls.append((repo, sha, run))
        return f"cr_{len(self.calls)}"


@pytest.mark.asyncio
async def test_publish_calls_the_forge_and_records_it() -> None:
    forge = _Forge()
    recorded: list[tuple[str, dict[str, object]]] = []
    run = describe_phase("VERIFY")
    check_id = await publish(forge, repo="r", sha="s", run=run, record=lambda k, d: recorded.append((k, d)))
    assert check_id == "cr_1"
    assert forge.calls[0][0] == "r" and forge.calls[0][1] == "s"
    assert any(k == "check_run" for k, _ in recorded)


@pytest.mark.asyncio
async def test_a_forge_that_refuses_a_status_does_not_raise() -> None:
    """The badge is a convenience; the review is the product. A refused status must not fail a run."""
    forge = _Forge(raises=RuntimeError("nope"))
    recorded: list[tuple[str, dict[str, object]]] = []
    check_id = await publish(
        forge,
        repo="r",
        sha="s",
        run=describe_phase("VERIFY"),
        record=lambda k, d: recorded.append((k, d)),
    )
    assert check_id == ""
    assert any(k == "degraded" and d.get("capability") == "check_run" for k, d in recorded)


@pytest.mark.asyncio
async def test_cancellation_is_never_swallowed_by_the_status_path() -> None:
    """A kill is not a status failure. Swallowing it here would make the kill switch unreliable at the
    last moment of a run, which is exactly when it is most needed."""
    from vigil.errors import Cancelled

    forge = _Forge(raises=Cancelled("stop", "test"))
    with pytest.raises(Cancelled):
        await publish(forge, repo="r", sha="s", run=describe_phase("VERIFY"))
