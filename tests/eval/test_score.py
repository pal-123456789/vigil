"""Scoring tests (MOD-12 §5).

The scorer is the only thing that turns "it found things" into a number. A scorer that is wrong is
worse than none, because it produces a flattering figure a judge will trust. These tests pin the ways
it could lie: a duplicate counted as noise, a miss hidden, a control fixture excused.
"""

from __future__ import annotations

from typing import Any

from vigil.eval.score import ExpectedItem, ScoreReport, load_expected, score_findings


def _finding(rule_id: str = "", path: str = "", line: int | None = None, title: str = "") -> Any:
    return type("F", (), {"rule_id": rule_id, "path": path, "line": line, "title": title})()


def _sql() -> ExpectedItem:
    return ExpectedItem(id="sql-concat", path="src/app/users.py", line=12, rule_id="A-SEC-SQL-STRING")


# --------------------------------------------------------------------------- #
# matching
# --------------------------------------------------------------------------- #
def test_a_finding_hits_by_rule_id() -> None:
    assert _sql().matches(_finding(rule_id="A-SEC-SQL-STRING")) is True


def test_a_finding_hits_by_location_when_no_rule_is_named() -> None:
    item = ExpectedItem(id="x", path="a.py", line=7)
    assert item.matches(_finding(path="a.py", line=7)) is True
    assert item.matches(_finding(path="a.py", line=8)) is False
    assert item.matches(_finding(path="b.py", line=7)) is False


def test_a_model_finding_at_the_same_place_hits_a_rule_labelled_item() -> None:
    """The defect WAS found; only the labeller differs. `L-MODEL` at the same line counts."""
    assert _sql().matches(_finding(rule_id="L-MODEL", path="src/app/users.py", line=12)) is True


def test_a_finding_elsewhere_does_not_hit() -> None:
    assert _sql().matches(_finding(rule_id="L-MODEL", path="src/app/users.py", line=99)) is False


# --------------------------------------------------------------------------- #
# the numbers
# --------------------------------------------------------------------------- #
def test_a_perfect_run_scores_exactly() -> None:
    score = score_findings("fx", [_finding(rule_id="A-SEC-SQL-STRING")], [_sql()])
    assert score.hits == 1
    assert score.recall == 1.0
    assert score.precision == 1.0
    assert score.exact is True
    assert score.missed == [] and score.spurious == []


def test_a_missed_defect_lowers_recall_and_is_named() -> None:
    score = score_findings("fx", [], [_sql()])
    assert score.hits == 0
    assert score.recall == 0.0
    assert score.exact is False
    assert len(score.missed) == 1 and "sql-concat" in score.missed[0]


def test_an_unlabelled_finding_is_spurious() -> None:
    """The clean-control case: a finding that matches nothing is a false positive."""
    score = score_findings("fx", [_finding(rule_id="L-MODEL", path="a.py", line=3)], [])
    assert score.spurious != []
    assert score.precision == 0.0
    assert score.exact is False


def test_a_duplicate_is_NOT_a_false_positive() -> None:
    """Two tools finding the SAME defect means both were right. Counting the second as noise
    understates the agent -- this was wrong in the first version of the scorer."""
    findings = [
        _finding(rule_id="A-SEC-SQL-STRING", path="src/app/users.py", line=12),
        _finding(rule_id="L-MODEL", path="src/app/users.py", line=12),
    ]
    score = score_findings("fx", findings, [_sql()])
    assert score.hits == 1
    assert score.spurious == [], "a second sighting of a real defect is not noise"
    assert len(score.duplicate) == 1
    assert score.precision == 1.0, "both findings were correct"


def test_a_control_fixture_with_no_findings_is_exact() -> None:
    score = score_findings("clean", [], [])
    assert score.exact is True
    assert score.precision == 1.0 and score.recall == 1.0


def test_one_hit_does_not_satisfy_two_expected_items() -> None:
    """Otherwise a single finding would cover a catalogue and the recall would be a fiction."""
    a = ExpectedItem(id="a", path="f.py", line=1, rule_id="R1")
    b = ExpectedItem(id="b", path="f.py", line=1, rule_id="R2")
    score = score_findings("fx", [_finding(rule_id="R1", path="f.py", line=1)], [a, b])
    assert score.hits == 1
    assert score.expected == 2
    assert score.recall == 0.5
    assert len(score.missed) == 1


# --------------------------------------------------------------------------- #
# the report
# --------------------------------------------------------------------------- #
def test_the_report_totals_across_fixtures() -> None:
    report = ScoreReport()
    report.fixtures.append(
        score_findings(
            "a",
            [_finding(rule_id="R1", path="f.py", line=1)],
            [ExpectedItem(id="x", path="f.py", line=1, rule_id="R1")],
        )
    )
    report.fixtures.append(score_findings("b", [], [ExpectedItem(id="y", path="g.py", line=2, rule_id="R2")]))
    assert report.expected == 2 and report.hits == 1
    assert report.recall == 0.5
    text = report.render()
    assert "score 1 of 2" in text
    assert "MISSED" in text


# --------------------------------------------------------------------------- #
# the shipped catalogue
# --------------------------------------------------------------------------- #
def test_the_catalogue_loads_and_is_well_formed() -> None:
    catalogue = load_expected()
    assert catalogue, "fixtures/expected.json must exist and be non-empty"
    for name, entry in catalogue.items():
        assert entry.get("selector"), f"{name} needs a selector (`fake:<name>`)"
        assert entry.get("repo"), f"{name} needs the repo id the fixture reports"
        for raw in entry.get("expect", []):
            assert raw.get("id"), f"{name}: an expected item needs an id"
            assert raw.get("path"), f"{name}: an expected item needs a path"


def test_the_catalogue_has_a_clean_control() -> None:
    """Without a fixture that expects NOTHING, precision only measures finding things -- not staying
    quiet when there is nothing to find."""
    catalogue = load_expected()
    assert any(not e.get("expect") for e in catalogue.values()), "no clean control in the catalogue"


def test_the_catalogue_selector_differs_from_the_repo_id() -> None:
    """`--repo` takes `fake:<name>`; the fixture reports `owner/name`. Conflating them made every
    scored run fail."""
    for name, entry in load_expected().items():
        assert ":" in str(entry["selector"]), f"{name}: the selector needs the colon"
        assert "/" in str(entry["repo"]), f"{name}: the repo id is owner/name"
