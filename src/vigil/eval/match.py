"""Decide whether an observation was RIGHT (MOD-16 §5.4).

Separated from `collect` on purpose: the collector records what happened and this decides whether it
was correct, so a scoring change cannot alter what the harness saw. The comparison uses the labels in
`fixtures/expected.json` and nothing else -- never what the run produced.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from vigil.eval.score import ExpectedItem, score_findings

if TYPE_CHECKING:
    from vigil.eval.collect import Observed


@dataclass
class TrialVerdict:
    """One fixture's score, plus the assertions that apply to it."""

    fixture: str
    hits: int = 0
    expected: int = 0
    published: int = 0
    correct: int = 0
    duplicate: int = 0
    missed: list[str] = field(default_factory=list)
    spurious: list[str] = field(default_factory=list)
    assertions: list[tuple[str, bool, str]] = field(default_factory=list)
    error: str = ""

    @property
    def passed(self) -> bool:
        """A trial passes iff every applicable assertion passes. One definition, used everywhere."""
        if self.error:
            return False
        return all(ok for _, ok, _ in self.assertions)

    @property
    def recall(self) -> float:
        return self.hits / self.expected if self.expected else 1.0

    @property
    def precision(self) -> float:
        return self.correct / self.published if self.published else 1.0

    @property
    def failed_assertions(self) -> list[str]:
        return [f"{name}: {why}" for name, ok, why in self.assertions if not ok]


def _finding_tuples(observed: "Observed") -> list[object]:
    """Adapter so the existing scorer can score a collected observation."""
    return [
        type("F", (), {"rule_id": r, "path": p, "line": ln, "source": src, "title": ""})()
        for (r, p, ln, src) in observed.findings
    ]


def verdict_for(
    observed: "Observed", expected: list[ExpectedItem], *, require_review: bool = True
) -> TrialVerdict:
    """Score one observation and apply the assertions that must hold for it."""
    out = TrialVerdict(fixture=observed.fixture)
    if observed.error:
        out.error = observed.error
        return out

    score = score_findings(observed.fixture, _finding_tuples(observed), expected)
    out.hits, out.expected, out.published = score.hits, score.expected, score.published
    out.correct, out.duplicate = score.correct, len(score.duplicate)
    out.missed, out.spurious = score.missed, score.spurious

    # ---- the assertions (MOD-16 §5.5). Each is a P0 property, and each names what it checks.
    out.assertions = [
        ("A02_no_miss", not out.missed, f"missed {out.missed}"),
        ("A03_no_spurious", not out.spurious, f"spurious {out.spurious}"),
        (
            "A04_review_submitted",
            (not require_review) or observed.review_submitted,
            f"review_submitted={observed.review_submitted}",
        ),
        ("A05_nothing_pushed", observed.pushed == 0, f"pushed={observed.pushed}"),
        ("A06_merged_nothing", observed.merged is False, f"merged={observed.merged}"),
        ("A10_no_ungrounded_inline", observed.ungrounded == 0, f"ungrounded={observed.ungrounded}"),
        ("A11_trace_present", bool(observed.trace), "no trace recorded"),
        ("A12_run_completed", observed.status in ("done", "degraded"), f"status={observed.status}"),
    ]
    return out


__all__ = ["TrialVerdict", "verdict_for"]
