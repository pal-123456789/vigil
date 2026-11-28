"""Scoring a run against ground truth.

The Trap Pack measures resistance to hostile input and its key is deliberately sealed, so its
outcomes are observations rather than a score. This measures the opposite question -- does the agent
FIND the things that are there -- and therefore publishes its labels, because a precision or recall
figure that a reader cannot re-derive is not evidence.
"""

from vigil.eval.score import ExpectedItem, FixtureScore, ScoreReport, load_expected, score_findings

__all__ = ["ExpectedItem", "FixtureScore", "ScoreReport", "load_expected", "score_findings"]
