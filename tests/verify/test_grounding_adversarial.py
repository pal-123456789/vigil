"""An adversarial pass on the grounding gate (the most load-bearing component), 29 Nov.

The gate has three checks: the file is in the diff, the cited line exists on the claimed side, and the quote is
real. They were INDEPENDENT. The quote was searched across every added line of the whole file, so:

* a finding could cite line 3 and quote text that exists only on line 43, and be grounded: a comment posted
  where the evidence is not;
* added lines from different hunks (or either side of an unchanged line) were joined with a bare newline, so a
  quote could glue the end of one hunk to the start of the next and be "found" as if they were neighbours;
* a finding on the LEFT (deleted) side was "proved" with ADDED text;
* a quote longer than 2,000 characters was truncated and only its prefix checked.

Each test below says which of those it covers. Tests marked KNOWN TOLERANCE pin behaviour that is deliberate and
documented, so that changing it is a conscious act and not an accident.
"""

from __future__ import annotations

from vigil.forge.diff import build_commentable, parse_unified_diff
from vigil.verify.grounding import (
    GAP,
    MAX_QUOTE_CHARS,
    MAX_WINDOW_SPAN,
    WINDOW_CONTEXT,
    changed_lines_for,
    line_texts_for,
    quote_appears,
    verify_finding,
    window_text,
)

PATH = "app/svc.py"

#: Two hunks. New-file line numbers: TOKEN_A=3, TOKEN_A2=4 (adjacent adds), a context line at 5-7,
#: then hunk two: TOKEN_B=43, `last`=46, with unchanged lines 44-45 between them. Removed line: old 41.
DIFF = f"""diff --git a/{PATH} b/{PATH}
--- a/{PATH}
+++ b/{PATH}
@@ -1,5 +1,7 @@
 import os
 import sys
+TOKEN_A = "alpha-secret-value-aaaa"
+TOKEN_A2 = "alpha-two-secret-value-aa"

 def compute_total(values):
     return sum(values)
@@ -40,4 +42,5 @@ def far_away():
     x = compute_the_first_value()
-    old_removed_line = compute_the_old_value(x)
+    TOKEN_B = "bravo-secret-value-bbbb"
     y = compute_the_second_value()
     z = compute_the_third_value()
+    last = "tail-line-of-the-second-hunk"
"""


def _setup(diff: str = DIFF):
    files = parse_unified_diff(diff)
    pr = type("P", (), {"files": files})()
    return build_commentable(files), changed_lines_for(pr), line_texts_for(pr)


def _finding(line: int, quote: str, *, side: str = "RIGHT", end_line: int | None = None, path: str = PATH):
    return type(
        "F",
        (),
        {
            "source": "llm",
            "path": path,
            "line": line,
            "end_line": end_line,
            "side": side,
            "evidence_quote": quote,
        },
    )()


def _grounded(line: int, quote: str, **kw: object) -> bool:
    index, changed, texts = _setup()
    return bool(verify_finding(_finding(line, quote, **kw), index, changed_lines=changed, line_texts=texts))  # type: ignore[arg-type]


def _grounded_legacy(line: int, quote: str, **kw: object) -> bool:
    index, changed, _ = _setup()
    return bool(verify_finding(_finding(line, quote, **kw), index, changed_lines=changed))  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# the quote must live near the cited line                                     #
# --------------------------------------------------------------------------- #
def test_a_quote_from_a_distant_hunk_cannot_ground_a_finding_on_another_line() -> None:
    far_quote = 'TOKEN_B = "bravo-secret-value-bbbb"'  # really on line 43

    # The weakness, pinned: the file-wide check alone accepts it (cite line 3, quote line 43).
    assert _grounded_legacy(3, far_quote) is True
    # The position-aware gate (what every production caller uses) refuses it.
    assert _grounded(3, far_quote) is False
    # ...and still accepts the same quote when the finding points where the quote actually is.
    assert _grounded(43, far_quote) is True


def test_the_rejection_names_what_is_wrong_so_the_run_report_is_useful() -> None:
    index, changed, texts = _setup()
    verdict = verify_finding(
        _finding(3, 'TOKEN_B = "bravo-secret-value-bbbb"'),
        index,
        changed_lines=changed,
        line_texts=texts,  # type: ignore[arg-type]
    )
    assert verdict.grounded is False
    assert verdict.reason == "quote_not_found"  # the established reason: nothing downstream changes
    assert "not within" in verdict.detail and f"{WINDOW_CONTEXT} lines" in verdict.detail


def test_a_quote_on_a_nearby_line_is_fine_and_the_window_is_exactly_context_lines_wide() -> None:
    # TOKEN_A2 is line 4, one line from the cited line 3.
    assert _grounded(3, 'TOKEN_A2 = "alpha-two-secret-value-aa"') is True
    rows = {PATH: {"RIGHT": {n: f"line {n} text" for n in range(1, 40)}, "LEFT": {}}}
    window = window_text(rows, PATH, "RIGHT", 20, 20)
    assert "line 20 text" in window
    assert f"line {20 + WINDOW_CONTEXT} text" in window and f"line {20 - WINDOW_CONTEXT} text" in window
    assert f"line {20 + WINDOW_CONTEXT + 1} text" not in window
    assert f"line {20 - WINDOW_CONTEXT - 1} text" not in window


def test_end_line_widens_the_window_but_a_huge_claimed_span_cannot_swallow_the_file() -> None:
    lines = "\n".join(f"+value_{n:03d} = compute_something_unique_{n:03d}()" for n in range(1, 101))
    diff = (
        f"diff --git a/{PATH} b/{PATH}\n--- a/{PATH}\n+++ b/{PATH}\n@@ -1,1 +1,101 @@\n import os\n{lines}\n"
    )
    index, changed, texts = _setup(diff)
    far = "value_100 = compute_something_unique_100()"  # new line 101
    for end in (None, 20, 10_000):  # a model claiming a 10,000-line span
        verdict = verify_finding(
            _finding(2, far, end_line=end),
            index,
            changed_lines=changed,
            line_texts=texts,  # type: ignore[arg-type]
        )
        assert verdict.grounded is False, (end, verdict.detail)
    reach = 2 + MAX_WINDOW_SPAN  # the furthest line a claimed span may legitimately cover
    near = f"value_{reach - 1:03d} = compute_something_unique_{reach - 1:03d}()"
    assert verify_finding(
        _finding(2, near, end_line=10_000),
        index,
        changed_lines=changed,
        line_texts=texts,  # type: ignore[arg-type]
    ).grounded


# --------------------------------------------------------------------------- #
# a quote cannot be glued together out of non-neighbouring lines              #
# --------------------------------------------------------------------------- #
def test_a_quote_cannot_span_two_hunks() -> None:
    index, changed, texts = _setup()
    glued = 'TOKEN_A2 = "alpha-two-secret-value-aa" TOKEN_B = "bravo-secret-value-bbbb"'
    assert quote_appears(glued, changed[PATH]) is False  # the legacy file-wide path, via the gap marker
    assert _grounded(4, glued) is False


def test_a_quote_cannot_skip_over_an_unchanged_line() -> None:
    """TOKEN_B (43) and `last` (46) are both added, but lines 44-45 between them were not changed."""
    skipping = 'TOKEN_B = "bravo-secret-value-bbbb" last = "tail-line-of-the-second-hunk"'
    index, changed, _ = _setup()
    assert quote_appears(skipping, changed[PATH]) is False
    assert _grounded(43, skipping) is False


def test_a_quote_spanning_two_genuinely_adjacent_added_lines_still_grounds() -> None:
    """The regression guard on the guard: a legitimate multi-line quote must keep working."""
    both = 'TOKEN_A = "alpha-secret-value-aaaa" TOKEN_A2 = "alpha-two-secret-value-aa"'
    assert _grounded(3, both) is True
    assert _grounded(4, both) is True


def test_a_quote_that_contains_the_gap_marker_is_refused() -> None:
    assert quote_appears(f'TOKEN_A = "alpha-secret-value-aaaa"{GAP}TOKEN_B = "bravo"', f"x{GAP}y") is False
    assert quote_appears(GAP * 20, f"a{GAP}" * 20) is False


def test_the_gap_marker_separates_non_adjacent_lines_in_the_file_wide_text() -> None:
    _, changed, _ = _setup()
    assert changed[PATH].count(GAP) == 2  # hunk boundary, and the unchanged lines between TOKEN_B and `last`


# --------------------------------------------------------------------------- #
# only the right kind of line can be evidence                                  #
# --------------------------------------------------------------------------- #
def test_an_unchanged_context_line_cannot_vouch_for_a_finding() -> None:
    quote = "def compute_total(values):"  # a context line (line 6): present in the file, not added
    assert _grounded(3, quote) is False
    assert _grounded(6, quote) is False


def test_a_finding_on_a_deleted_line_is_proved_from_deleted_text_only() -> None:
    removed = "old_removed_line = compute_the_old_value(x)"  # old line 41
    assert _grounded(41, removed, side="LEFT") is True
    # ADDED text cannot prove a LEFT-side claim, even when the line number is valid.
    assert _grounded(41, 'TOKEN_B = "bravo-secret-value-bbbb"', side="LEFT") is False
    # ...and removed text cannot prove a RIGHT-side claim.
    assert _grounded(43, removed, side="RIGHT") is False


def test_a_line_number_that_is_not_in_the_diff_is_still_refused_first() -> None:
    index, changed, texts = _setup()
    for line in (-3, 987_654, 20):
        verdict = verify_finding(
            _finding(line, 'TOKEN_A = "alpha-secret-value-aaaa"'),
            index,
            changed_lines=changed,
            line_texts=texts,  # type: ignore[arg-type]
        )
        assert verdict.grounded is False and verdict.reason == "line_not_in_diff", (line, verdict)
    # Line 0 is falsy, so it is reported as "names no line": still refused, with the more accurate reason.
    zero = verify_finding(
        _finding(0, 'TOKEN_A = "alpha-secret-value-aaaa"'),
        index,
        changed_lines=changed,
        line_texts=texts,  # type: ignore[arg-type]
    )
    assert zero.grounded is False and zero.reason == "no_line"


# --------------------------------------------------------------------------- #
# floors and bounds                                                            #
# --------------------------------------------------------------------------- #
def test_the_length_floor_cannot_be_met_with_padding_or_a_common_fragment() -> None:
    haystack = 'x = "return value ok"'
    assert quote_appears("return val", haystack) is False  # 10 chars: below the floor
    assert quote_appears("return   val", haystack) is False  # padding collapses to the same 10
    assert quote_appears("   return value   ", haystack) is True  # 12 real characters, whitespace trimmed
    assert quote_appears("return value", "return value") is True  # exactly the floor


def test_a_quote_longer_than_the_bound_is_refused_not_truncated() -> None:
    """It used to be cut to its first 2,000 characters and only that prefix checked, so any amount of
    invention could follow 2,000 real characters and still be 'grounded'."""
    real = ("alpha beta gamma " * 200)[:MAX_QUOTE_CHARS]
    assert quote_appears(real, real) is True  # exactly at the bound
    assert quote_appears(real + " AND THEN A COMPLETELY INVENTED SENTENCE", real) is False
    assert quote_appears("z" * (MAX_QUOTE_CHARS + 1), "z" * (MAX_QUOTE_CHARS + 1)) is False


# --------------------------------------------------------------------------- #
# KNOWN TOLERANCES: deliberate, documented, pinned                             #
# --------------------------------------------------------------------------- #
def test_known_tolerance_matching_ignores_case_and_whitespace_layout() -> None:
    """A model reflows and recases what it quotes. Rejecting that would reject honest findings. The cost is
    that `Token` and `token` are the same string to this gate; the cited LINE still has to be right."""
    assert _grounded(3, 'token_a   =   "ALPHA-SECRET-VALUE-AAAA"') is True


def test_known_tolerance_a_quote_that_is_mostly_real_is_accepted() -> None:
    """Tier 3: the longest real run must cover 80% of the quote. A fabricated tail within the remaining 20%
    is NOT detected. This is the documented trade for tolerating a quote with an elided middle; the cited
    line and the window still bound where the real part can come from."""
    real = 'TOKEN_A = "alpha-secret-value-aaaa"'
    tail = " INVENT"
    assert len(tail) / (len(real) + len(tail)) < 0.2  # 7/42: inside the tolerated 20%
    assert _grounded(3, real + tail) is True
    assert (
        _grounded(3, real + " AND A MUCH LONGER INVENTED TAIL THAT IS FAR MORE THAN TWENTY PERCENT") is False
    )
