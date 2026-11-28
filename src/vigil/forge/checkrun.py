"""The commit status surface (MOD-04 F12a, MOD-09 `final_check_state`).

A review that runs invisibly is a review a human cannot watch. This publishes the run's state as a
commit status, so the pull request shows "Vigil is reviewing" and then a conclusion.

Two rules shape it:

* **It is a REPORT, never a gate.** A status that fails could block a merge if a branch protection rule
  depended on it, and this project's whole position is that a human decides. The conclusion is
  therefore always a non-blocking one, and the note says what was found rather than "required".
* **A failure to publish is not a failure of the review.** The surface is best-effort: a forge that cannot
  accept a status must not turn a completed review into a failed run. It is recorded and the run
  continues, because the review is the product and the badge is a convenience.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

#: The states a commit status may carry. GitHub's own vocabulary, kept to three so an unexpected value
#: cannot be published by accident.
STATUS_STATES: tuple[str, ...] = ("pending", "success", "failure", "error")

#: The phase -> human-readable progress line. A judge watching the PR sees which phase the run is in
#: without opening the trace.
PHASE_LABEL: dict[str, str] = {
    "INIT": "starting",
    "PLAN": "planning",
    "GATHER": "reading the pull request",
    "ANALYZE": "analysing the diff",
    "VERIFY": "running the tests in a sandbox",
    "ACT": "composing the review",
    "SUMMARIZE": "posting the review",
    "DONE": "review complete",
}


@dataclass(frozen=True)
class CheckRun:
    """One status publication."""

    state: str
    description: str
    context: str = "vigil/review"
    target_url: str = ""

    def __post_init__(self) -> None:
        if self.state not in STATUS_STATES:
            raise ValueError(f"unknown status {self.state!r}; expected one of {STATUS_STATES}")

    def as_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "description": self.description[:140],  # GitHub truncates at 140
            "context": self.context,
            "target_url": self.target_url,
        }


def describe_phase(phase: str, findings: int = 0) -> CheckRun:
    """The status while a run is in progress.

    `pending`, not `success`: a run in flight has not succeeded at anything yet, and publishing a
    success early would make the badge lie for the length of the run.
    """
    label = PHASE_LABEL.get(phase, phase.lower())
    detail = f"Vigil: {label}"
    if findings:
        detail = f"Vigil: {label} ({findings} finding(s) so far)"
    return CheckRun(state="pending", description=detail)


def describe_outcome(*, status: str, findings: int, degraded: list[str], review_posted: bool) -> CheckRun:
    """The status at the end.

    The conclusion is `success` for a COMPLETED RUN, not for "the code is good": a reviewer that found
    three critical bugs still ran correctly, and marking it `failure` would say the agent failed. What
    it found is in the description, which is where a human reads it.
    """
    if status not in ("done", "degraded"):
        return CheckRun(state="error", description=f"Vigil could not finish: {status}"[:140])

    parts = [f"{findings} finding(s)"]
    if degraded:
        # Stated on the badge, not only in the trace: a reader who sees "passed" must also see that the
        # tests were not run in a sandbox.
        parts.append(f"degraded: {', '.join(sorted(degraded))}")
    if not review_posted:
        parts.append("no review posted")
    description = "Vigil: " + "; ".join(parts)
    state = "success" if review_posted else "error"
    return CheckRun(state=state, description=description[:140])


async def publish(forge: Any, *, repo: str, sha: str, run: CheckRun, record: Any = None) -> str:
    """Publish one status, best effort. Returns the id, or "" when the forge would not take it.

    Deliberately swallows the error: a review whose status call failed is still a review, and turning
    that into a failed run would punish the user for a UI problem. What is NOT swallowed is `Cancelled`,
    which must always propagate -- a kill is not a status failure.
    """
    from vigil.errors import Cancelled

    try:
        check_id = await forge.upsert_check_run(repo, sha, run)
    except Cancelled:
        raise
    except Exception as exc:  # noqa: BLE001 - the badge is a convenience, the review is the product
        if record is not None:
            record(
                "degraded",
                {
                    "capability": "check_run",
                    "why": f"{type(exc).__name__}: {str(exc)[:100]}",
                },
            )
        return ""
    if record is not None:
        record("check_run", run.as_dict() | {"check_id": str(check_id)})
    return str(check_id)


__all__ = [
    "PHASE_LABEL",
    "STATUS_STATES",
    "CheckRun",
    "describe_outcome",
    "describe_phase",
    "publish",
]
