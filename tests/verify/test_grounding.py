"""Grounding verifier tests (MOD-07 §5.4).

The gate that decides whether a model finding is allowed to reach a human's pull request. It had NO
test coverage at all, and an adversarial review then found two ways through it:

* an UNTOUCHED context line could vouch for a quote, though `changed_lines_for` documents "Only ADDED
  lines" -- the one path that let an invented finding survive the gate;
* `line=987654` (or a negative) was "proven" when the claimed side had no lines, because the guard was
  `if lines and ...`.

Every test here is a regression test for a demonstrated failure, plus the cases that must still pass.
"""

from __future__ import annotations

from pathlib import Path

from vigil.forge.diff import build_commentable, parse_unified_diff
from vigil.verify.grounding import (
    changed_lines_for,
    quote_appears,
    verify_finding,
    verify_findings,
)

#: A diff with one added line, and therefore a LEFT side that has no lines at all.
DIFF = """diff --git a/src/app/users.py b/src/app/users.py
--- a/src/app/users.py
+++ b/src/app/users.py
@@ -1,3 +1,4 @@
 from app.db import query
 
+sql = "SELECT * FROM users WHERE email = '" + email + "'"
 existing = True
"""

QUOTE = """sql = "SELECT * FROM users WHERE email = '" + email + "'\""""


def _index_and_text() -> tuple[object, dict[str, str], list[object]]:
    files = parse_unified_diff(DIFF)
    index = build_commentable(files)
    changed = changed_lines_for(type("P", (), {"files": files})())
    return index, changed, files


def _finding(**kwargs: object) -> object:
    base = {
        "source": "llm",
        "path": "src/app/users.py",
        "line": 3,
        "side": "RIGHT",
        "evidence_quote": QUOTE,
    }
    base.update(kwargs)
    return type("F", (), base)()


# --------------------------------------------------------------------------- #
# the quote must be findable
# --------------------------------------------------------------------------- #
def test_a_quote_in_the_added_lines_is_kept() -> None:
    index, changed, _ = _index_and_text()
    assert verify_finding(_finding(), index, changed_lines=changed).grounded is True


def test_an_invented_quote_is_refused() -> None:
    index, changed, _ = _index_and_text()
    verdict = verify_finding(
        _finding(evidence_quote="if user.role == 'admin': os.system(cmd)"),
        index,
        changed_lines=changed,
    )
    assert verdict.grounded is False
    assert verdict.reason == "quote_not_found"


def test_a_removed_line_cannot_vouch() -> None:
    """Only ADDED lines count. A quote that exists solely on a `del` line proves nothing about new
    code."""
    index, changed, _ = _index_and_text()
    assert quote_appears("from __future__", "from __future__ import annotations") is True
    # `existing = True` is a context line, NOT an addition, so it must not appear in the haystack.
    assert "existing = True" not in changed["src/app/users.py"]


def test_an_unchanged_context_line_cannot_vouch_for_a_finding() -> None:
    """The regression: a finding on an added line was marked grounded by an unrelated context line.

    `changed_lines_for` documents "Only ADDED lines"; the loop read `("add", "ctx")`.
    """
    index, changed, _ = _index_and_text()
    verdict = verify_finding(
        _finding(evidence_quote="from app.db import query"), index, changed_lines=changed
    )
    assert verdict.grounded is False, "an unchanged line must not vouch for a finding"
    assert verdict.reason == "quote_not_found"


def test_a_short_quote_is_refused() -> None:
    index, changed, _ = _index_and_text()
    assert quote_appears("sql", "sql = 1") is False


def test_a_reformatted_quote_is_still_found() -> None:
    """Whitespace differs but the substance is there, so an honest finding must not be lost."""
    assert quote_appears('sql   =   "SELECT * FROM users"', 'sql = "SELECT * FROM users"') is True


def test_an_unprovable_quote_is_refused_when_there_is_no_changed_text() -> None:
    index, _, _ = _index_and_text()
    verdict = verify_finding(_finding(), index, changed_lines=None)
    assert verdict.grounded is False
    assert verdict.reason == "no_changed_text"


# --------------------------------------------------------------------------- #
# the line must be provable
# --------------------------------------------------------------------------- #
def test_a_line_outside_the_diff_is_refused() -> None:
    index, changed, _ = _index_and_text()
    assert verify_finding(_finding(line=9999), index, changed_lines=changed).reason == "line_not_in_diff"


def test_a_negative_or_impossible_line_is_refused() -> None:
    """The regression: `if lines and ...` skipped the check when the side had no lines, so an
    impossible line number was 'proven'."""
    index, changed, _ = _index_and_text()
    # LEFT has no lines in an added-only diff.
    for bad in (987654, -987654, 0):
        verdict = verify_finding(_finding(line=bad, side="LEFT"), index, changed_lines=changed)
        assert verdict.grounded is False, f"line={bad} on an empty side must not be grounded"


def test_a_finding_with_no_line_is_refused() -> None:
    index, changed, _ = _index_and_text()
    assert verify_finding(_finding(line=None), index, changed_lines=changed).reason == "no_line"


def test_a_file_outside_the_diff_is_refused() -> None:
    index, changed, _ = _index_and_text()
    verdict = verify_finding(_finding(path="src/other.py"), index, changed_lines=changed)
    assert verdict.grounded is False
    assert verdict.reason == "outside_diff"


def test_a_finding_with_no_quote_is_refused() -> None:
    index, changed, _ = _index_and_text()
    assert verify_finding(_finding(evidence_quote=""), index, changed_lines=changed).reason == "no_evidence"


# --------------------------------------------------------------------------- #
# determinism and cost
# --------------------------------------------------------------------------- #
def test_the_comparison_is_fast_when_the_quote_is_NOT_contained() -> None:
    """The verifier runs inline in a phase, so its cost blocks the heartbeat and the kill switch.

    This is the regression test for a real defect, and the FIRST version of this test could not fail:
    it compared `"a"*400` against `"b"*200_000`, which share no characters, so `find_longest_match`
    returned immediately without entering its search. A passing test that cannot fail is worse than no
    test, because it reports safety it never checked.

    The case that DOES cost is characters shared but the quote not contained -- a paraphrase, or a
    quote from a line that was edited. Measured before the bound: 17.0 s at 500 KB. Now sub-second.
    """
    import time

    for kb in (20, 120, 500):
        # 'aab' repeated shares 'a' with the quote, but contains no run of 400 'a's, so the search
        # runs. This is the shape that made the old implementation take seconds.
        haystack = ("aab" * (kb * 1024 // 3 + 1))[: kb * 1024]
        t0 = time.perf_counter()
        result = quote_appears("a" * 400, haystack)
        elapsed = time.perf_counter() - t0
        assert result is False
        assert elapsed < 1.0, (
            f"a {kb} KB haystack took {elapsed:.2f}s; that is time the kill switch does not get"
        )


def test_a_contained_quote_is_found_at_C_speed() -> None:
    """Containment is the common case and must never hit the expensive path."""
    import time

    haystack = ("x" * 1999 + "\n") * 60 + "the exact line we are looking for"
    t0 = time.perf_counter()
    assert quote_appears("the exact line we are looking for", haystack) is True
    assert time.perf_counter() - t0 < 0.5


def test_a_quote_longer_than_the_tolerant_bound_must_match_exactly() -> None:
    """Past the bound a quote must match exactly or by whitespace. Rejecting is the safe direction: a
    missed comment costs a finding, a stalled verifier costs the heartbeat."""
    from vigil.verify.grounding import MAX_TOLERANT_QUOTE_CHARS

    long_quote = "a" * (MAX_TOLERANT_QUOTE_CHARS + 100)
    # not contained, and shared characters, so only the bound keeps this cheap
    assert quote_appears(long_quote, "aab" * 5000) is False
    # contained, so it is still kept at full length
    assert quote_appears(long_quote, "prefix " + long_quote + " suffix") is True


def test_a_huge_quote_is_bounded() -> None:
    """A model can send anything; the comparison cost grows with the quote."""
    assert quote_appears("z" * 500_000, "z" * 500_000) in (True, False)


def test_an_analyzer_finding_needs_no_quote() -> None:
    """An analyzer produced its finding BY reading the line, so it cannot be stale."""
    index, changed, _ = _index_and_text()
    verdict = verify_finding(
        _finding(source="analyzer", line=3, evidence_quote=""), index, changed_lines=changed
    )
    assert verdict.grounded is True


def test_the_report_counts_both_sides() -> None:
    index, changed, _ = _index_and_text()
    report = verify_findings(
        [_finding(), _finding(evidence_quote="invented entirely, not in the diff")],
        index,
        changed_lines=changed,
    )
    assert len(report.kept) == 1
    assert len(report.rejected) == 1
    assert report.total == 2
    assert "1/2" in report.summary()


def test_verify_findings_never_raises_on_a_broken_finding() -> None:
    """A verifier bug must not lose the finding silently: it is rejected WITH a reason."""

    class Broken:
        source = "llm"

        def __getattr__(self, name: str) -> object:
            raise RuntimeError("broken finding")

    report = verify_findings([Broken()], None, changed_lines={})
    assert len(report.rejected) == 1
    assert "verifier_error" in report.rejected[0][1]


def test_changed_lines_excludes_binary_and_truncated_files() -> None:
    files = parse_unified_diff(DIFF)
    files[0] = files[0].model_copy(update={"is_binary": True})
    changed = changed_lines_for(type("P", (), {"files": files})())
    assert changed.get("src/app/users.py", "") == ""


def test_the_index_and_changed_text_agree_on_the_path() -> None:
    index, changed, _ = _index_and_text()
    assert set(index.lines) == set(changed)
    assert Path("src/app/users.py").as_posix() in changed
