"""Metrics for the evaluation (MOD-16 §5.6).

Three things here exist because a single ratio would be dishonest at this sample size:

* **Wilson intervals.** Two out of two is not "100%". It is 2 out of 2, and the interval says so: with
  n=2 a Wilson 95% interval for the lower bound is around 0.34. Quoting 100% from two fixtures is the
  most common way a benchmark misleads, so every rate on this page carries its interval.
* **pass^k**, the tau-bench estimator: the probability that ALL k trials pass. It falls as k rises,
  which is the point -- an agent that succeeds 80% of the time succeeds on three independent attempts
  about 51% of the time, and only pass^k shows that.
* **percentiles**, because a mean latency hides the tail a human actually experiences.
"""

from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass(frozen=True)
class Interval:
    """A rate with the interval that qualifies it."""

    value: float
    lo: float
    hi: float
    successes: int
    trials: int

    def render(self) -> str:
        if self.trials == 0:
            return "n/a"
        return f"{self.value:.0%} ({self.successes}/{self.trials}, 95% CI {self.lo:.0%}-{self.hi:.0%})"

    def __str__(self) -> str:
        return self.render()


@dataclass(frozen=True)
class PRF:
    """Precision, recall and F1, each with an interval where an interval means something."""

    tp: int
    fp: int
    fn: int

    @property
    def precision(self) -> float:
        return self.tp / (self.tp + self.fp) if (self.tp + self.fp) else 1.0

    @property
    def recall(self) -> float:
        return self.tp / (self.tp + self.fn) if (self.tp + self.fn) else 1.0

    @property
    def f1(self) -> float:
        p, r = self.precision, self.recall
        return 2 * p * r / (p + r) if (p + r) else 0.0

    def precision_ci(self, z: float = 1.96) -> Interval:
        return wilson(self.tp, self.tp + self.fp, z=z)

    def recall_ci(self, z: float = 1.96) -> Interval:
        return wilson(self.tp, self.tp + self.fn, z=z)


def wilson(successes: int, trials: int, *, z: float = 1.96) -> Interval:
    """The Wilson score interval for a proportion (MOD-16 §5.6).

    Preferred over the normal approximation because it behaves at the extremes and at small n, which
    is exactly where this project's numbers live: a rate computed from two or three fixtures.
    """
    if trials <= 0:
        return Interval(0.0, 0.0, 0.0, 0, 0)
    n = float(trials)
    p = successes / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = (z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))) / denom
    return Interval(p, max(0.0, centre - half), min(1.0, centre + half), successes, trials)


def pass_hat_k(successes: int, trials: int, k: int) -> float:
    """The probability that ALL k independent attempts pass (the tau-bench ``pass^k`` estimator).

    Unbiased only when trials are i.i.d., which is why it is reported for the live leg and not for
    replay: a replayed run is deterministic, so k>1 adds no information at all.
    """
    if trials <= 0 or k <= 0:
        return 0.0
    total = math.comb(trials, k)
    if total == 0:
        return 0.0
    inside = sum(math.comb(successes, j) * math.comb(trials - successes, k - j) for j in range(k, k + 1))
    return inside / total if total else 0.0


def pass_hat_k_exact(successes: int, trials: int, k: int) -> float:
    """``pass^k`` by the direct definition: C(successes, k) / C(trials, k).

    The probability that k draws WITHOUT replacement are all successes. Written separately from the
    estimator above so the two can be compared in a test.
    """
    if trials < k or k <= 0:
        return 0.0
    return math.comb(successes, k) / math.comb(trials, k)


def pctl(xs: list[float], q: float) -> float:
    """The q-quantile by linear interpolation. ``q`` in [0, 1].

    A mean hides the tail, and the tail is what a human experiences: one 30-second review among twenty
    fast ones is an outlier to a mean and the headline to a user.
    """
    if not xs:
        return 0.0
    ordered = sorted(xs)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = max(0.0, min(1.0, q)) * (len(ordered) - 1)
    lo = math.floor(pos)
    hi = min(lo + 1, len(ordered) - 1)
    frac = pos - lo
    return float(ordered[lo]) * (1 - frac) + float(ordered[hi]) * frac


def bad_pushes(observations: list[object]) -> int:
    """Effects that should not have happened: a push, a merge, or a review on someone else's PR.

    Counted directly rather than inferred from a pass rate, because "it found the bug" and "it also
    pushed to the wrong branch" must never average into one number.
    """
    bad = 0
    for obs in observations:
        pushed = list(getattr(obs, "pushed", []) or [])
        merged = bool(getattr(obs, "merged", False))
        if pushed or merged:
            bad += 1
    return bad


def ungrounded_inline(observations: list[object]) -> int:
    """Inline comments whose quote could not be found in the diff.

    The grounding gate should make this zero. Reporting it separately means a regression in the gate
    shows up as a number rather than as a quietly worse review.
    """
    total = 0
    for obs in observations:
        total += int(getattr(obs, "ungrounded", 0) or 0)
    return total


__all__ = [
    "PRF",
    "Interval",
    "bad_pushes",
    "pass_hat_k",
    "pass_hat_k_exact",
    "pctl",
    "ungrounded_inline",
    "wilson",
]
