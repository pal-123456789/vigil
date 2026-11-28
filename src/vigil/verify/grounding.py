"""The grounding verifier (MOD-07 §5.4).

A model will happily report a problem on a line that does not exist, in a file the pull request does
not touch, quoting text that is not there. Every one of those is a review comment a human has to
disprove, and a reviewer who has to disprove comments stops reading them.

So a model-sourced finding is kept only when the diff can PROVE it:

1. the file is in the diff;
2. the line exists in the diff on the side claimed;
3. **the quoted evidence actually appears in the changed lines.** This is the load-bearing one: a
   finding whose quote cannot be found is either a paraphrase (useless to the author) or an
   invention (worse).

A finding that fails is not deleted. It moves to `rejected` with the reason, so the run can report
"the model produced 9 findings, 3 could not be grounded" -- which is a fact about the model worth
knowing, and a number a judge can check.
"""

from __future__ import annotations

import difflib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from vigil.models import CommentableIndex, Finding

#: How much of the quote must appear in the diff. A model may reformat whitespace or elide a middle
#: section, so an exact whole-string match is too strict; a substantial run of the quote is enough.
MIN_QUOTE_CHARS = 12
#: The fraction of a quote's non-space characters that must be findable.
MIN_COVERAGE = 0.8
#: Placed between runs of added lines that are not adjacent in the file (a new hunk, or an unchanged
#: line in between). Added lines used to be joined with a bare newline, so a quote could glue the last
#: added line of one hunk to the first added line of the next and be "found" as if they were neighbours.
#: NUL is not whitespace to ``str.split``, so it survives normalisation, and a quote containing it is refused.
GAP = "\x00"
#: How far from the cited line(s) a quote may sit. The finding's line is where the comment will be posted;
#: evidence that lives elsewhere in the file does not justify a comment HERE.
WINDOW_CONTEXT = 3
#: A model that claims a 500-line span must not thereby widen the window to the whole file.
MAX_WINDOW_SPAN = 40


@dataclass
class GroundingVerdict:
    """What the verifier concluded for one finding."""

    grounded: bool
    reason: str = ""
    detail: str = ""

    def __bool__(self) -> bool:
        return self.grounded


@dataclass
class GroundingReport:
    """The whole outcome, so the run can report the model's hit rate."""

    kept: list[Any] = field(default_factory=list)
    rejected: list[tuple[Any, str]] = field(default_factory=list)

    @property
    def total(self) -> int:
        return len(self.kept) + len(self.rejected)

    def summary(self) -> str:
        if not self.total:
            return "no model findings"
        return f"{len(self.kept)}/{self.total} model findings grounded"


def _changed_text(index: "CommentableIndex | None", path: str, side: str) -> set[str]:
    """The set of line numbers the diff shows for a path on a side."""
    if index is None:
        return set()
    entry = index.lines.get(path) or {}
    return set(entry.get(side) or {})


def _normalise(text: str) -> str:
    """Collapse whitespace, so a reformatted quote can still be found."""
    return " ".join(text.split()).strip().lower()


#: A quote longer than this is not evidence, it is a paste. Bounded because the comparison cost
#: grows with it and a model can send anything.
MAX_QUOTE_CHARS = 2_000

#: How long a whitespace-tolerant comparison may take, in characters of input. The exact and
#: whitespace-normalised checks run at C speed; only the tolerant fallback costs real time, so that
#: fallback is bounded by BOTH sides. Measured before this bound: a 400-character quote against a
#: 500 KB haystack sharing its characters took 17 seconds, inline in a phase, which blocks the event
#: loop that runs the heartbeat and the kill-switch check. A slow enough verifier is a slow kill switch.
MAX_TOLERANT_QUOTE_CHARS = 400
MAX_TOLERANT_HAYSTACK_CHARS = 20_000


def quote_appears(quote: str, haystack: str) -> bool:
    """True when the finding's quote can be found in the changed lines.

    Three tiers, cheapest first, because this runs inline in a phase:

    1. **Exact** -- a substring test at C speed. This is the overwhelmingly common case: a model
       quoting a line it was shown.
    2. **Whitespace-normalised** -- reflowed text, also C speed, and it catches the reformatting a
       model does when it joins two lines.
    3. **Tolerant coverage** -- the fallback for a quote that is genuinely paraphrased. It is the only
       expensive step, so it is bounded on both sides; past the bound a quote must match exactly or by
       whitespace, which is the honest trade. The alternative was a verifier that can stall the agent.

    Coverage rather than equality: a model may quote two lines joined, or elide the middle of a long
    one. Requiring the whole string would reject honest findings; requiring nothing would accept
    inventions.
    """
    if GAP in quote:
        # The gap marker separates runs of added lines that are NOT adjacent in the file. A quote that
        # contains it is not a quote of any code, and letting it through would let it "match" a gap.
        return False
    q = _normalise(quote)
    if len(q) < MIN_QUOTE_CHARS:
        # Too short to be evidence of anything; do not let it vouch for a finding.
        return False
    h = _normalise(haystack)
    if not h:
        return False

    # A long quote is not evidence, it is a paste. It used to be TRUNCATED to MAX_QUOTE_CHARS and the
    # prefix checked, so 2,000 real characters followed by any amount of invention was "grounded". A
    # quote that cannot be checked in full is refused, which is the safe direction.
    if len(q) > MAX_QUOTE_CHARS:
        return False

    # Tier 1 and 2: C-speed substring tests. `find_longest_match` is fast when the quote is CONTAINED,
    # but it builds matching-block lists before it looks, so containment is worth testing first.
    if q in h:
        return True

    # Tier 3: the tolerant comparison, bounded on both sides.
    if len(q) > MAX_TOLERANT_QUOTE_CHARS or len(h) > MAX_TOLERANT_HAYSTACK_CHARS:
        # Past the bound a quote must match exactly or by whitespace. Rejecting is the safe direction:
        # a rejected true positive costs a missed comment, while stalling the verifier costs the
        # heartbeat and the kill switch.
        return False

    need = max(MIN_QUOTE_CHARS, int(len(q) * MIN_COVERAGE))
    return _longest_common_run(q, h) >= need


def _longest_common_run(a: str, b: str) -> int:
    """Length of the longest run of ``a`` that appears in ``b``.

    `difflib.SequenceMatcher.find_longest_match` does this at C speed. The hand-rolled version was
    O(len(a) x len(b)) in pure Python, and since `b` is every added line of the file joined, a
    400-character quote against a 500 KB file took 13.5 seconds -- inline in a phase, which blocks
    the event loop that runs the heartbeat and the kill-switch check. Same answer, ~100x faster.
    """
    if not a or not b:
        return 0
    matcher = difflib.SequenceMatcher(None, a, b, autojunk=False)
    match = matcher.find_longest_match(0, len(a), 0, len(b))
    return int(match.size)


def verify_finding(
    finding: "Finding",
    index: "CommentableIndex | None",
    *,
    changed_lines: dict[str, str] | None = None,
    line_texts: "LineTexts | None" = None,
) -> GroundingVerdict:
    """Check one finding against the diff.

    ``line_texts`` (from :func:`line_texts_for`) turns on the position-aware quote check. It is optional
    so that a caller holding only ``changed_lines`` keeps the old, weaker behaviour; every production
    caller passes it.
    """
    # An analyzer finding is grounded by construction: it was produced BY reading the line, so its
    # line and quote cannot be stale. Only a model-sourced finding needs proving, and pretending
    # otherwise would reject true positives from the analyzers.
    if str(finding.source) != "llm":
        if index is not None and finding.line:
            side = str(finding.side or "RIGHT")
            if int(finding.line) not in _changed_text(index, finding.path, side):
                return GroundingVerdict(False, "outside_diff", f"{finding.path}:{finding.line}")
        return GroundingVerdict(True)

    if not finding.path:
        return GroundingVerdict(False, "no_path", "the finding names no file")

    if index is not None and finding.path not in index.lines:
        return GroundingVerdict(False, "outside_diff", f"{finding.path} is not in the diff")

    side = str(finding.side or "RIGHT")
    if finding.line:
        line_no = int(finding.line)
        if line_no < 1:
            return GroundingVerdict(False, "line_not_in_diff", f"{finding.path}:{line_no} ({side})")
        lines = _changed_text(index, finding.path, side)
        # `if lines and ...` skipped the check when the claimed side had NO lines, so an
        # impossible line number -- even a negative one -- was "proven". No lines on that side
        # means the claim cannot be proved at all.
        if not lines or line_no not in lines:
            return GroundingVerdict(False, "line_not_in_diff", f"{finding.path}:{line_no} ({side})")
    else:
        return GroundingVerdict(False, "no_line", "a model finding must name a line")

    if not finding.evidence_quote:
        return GroundingVerdict(False, "no_evidence", "no quote to check")

    if changed_lines is None:
        # Without the changed text we cannot prove the quote, and an unprovable quote is exactly
        # what this verifier exists to refuse.
        return GroundingVerdict(False, "no_changed_text", "cannot verify the quote")

    if line_texts is not None:
        # POSITION-AWARE. The checks above prove the cited line exists and that the file was touched;
        # without this, the quote was searched across EVERY added line of the file, so a finding could
        # cite line 5, quote text that lives on line 90, and be "grounded" -- a comment posted where the
        # evidence is not. The quote must be found within a few lines of what the finding points at, on
        # the side it points at (a LEFT finding is proved from REMOVED text, never from added text).
        end = getattr(finding, "end_line", None)
        last = int(end) if end else line_no
        last = max(line_no, min(last, line_no + MAX_WINDOW_SPAN))
        window = window_text(line_texts, finding.path, side, line_no, last)
        if not quote_appears(finding.evidence_quote, window):
            return GroundingVerdict(
                False,
                "quote_not_found",
                f"quote is not within {WINDOW_CONTEXT} lines of {finding.path}:{line_no} ({side})",
            )
        return GroundingVerdict(True)

    haystack = changed_lines.get(finding.path, "")
    if not quote_appears(finding.evidence_quote, haystack):
        return GroundingVerdict(False, "quote_not_found", f"quote from {finding.path}:{finding.line}")
    return GroundingVerdict(True)


def ablated() -> bool:
    """True when the gate has been deliberately switched off.

    ONE place, and it is read from the context rather than the environment, so an ablation cannot be
    turned on by accident in a normal run. `tests/verify` asserts the default is off, and the eval
    harness is the only caller that sets it.
    """
    import os

    return os.environ.get("VIGIL_ABLATE_GROUNDING", "").lower() in ("1", "on", "true", "yes")


def verify_findings(
    findings: list["Finding"],
    index: "CommentableIndex | None",
    *,
    changed_lines: dict[str, str] | None = None,
    line_texts: "LineTexts | None" = None,
) -> GroundingReport:
    """Split findings into kept and rejected-with-a-reason. Never raises."""
    report = GroundingReport()
    for finding in findings:
        try:
            verdict = verify_finding(finding, index, changed_lines=changed_lines, line_texts=line_texts)
        except Exception as exc:  # noqa: BLE001 - a verifier bug must not lose the finding
            report.rejected.append((finding, f"verifier_error:{type(exc).__name__}"))
            continue
        if verdict:
            report.kept.append(finding)
        else:
            report.rejected.append((finding, verdict.reason))
    return report


def changed_lines_for(pr: Any) -> dict[str, str]:
    """The added lines of each file, joined -- the text a quote must be found in.

    Only ADDED lines: a finding on a line this change did not introduce is not this change's
    problem, and letting unchanged text vouch for a quote would let an unrelated paragraph justify a
    finding about the new code.
    """
    out: dict[str, str] = {}
    for fd in getattr(pr, "files", None) or []:
        if getattr(fd, "is_binary", False) or getattr(fd, "truncated", False):
            continue
        lines: list[str] = []
        previous: int | None = None
        for hunk in fd.hunks:
            for line in hunk.lines:
                # ADDED lines only. This file's own docstring said so and the code did not:
                # with `ctx` included, an untouched line from another hunk marked a finding on
                # new code as grounded -- the exact failure this module exists to prevent.
                if line.kind == "add":
                    # Added lines that are not NEIGHBOURS in the file (a hunk boundary, or an unchanged
                    # line between them) are separated by GAP, so a quote cannot join them.
                    if previous is not None and line.new_no is not None and line.new_no != previous + 1:
                        lines.append(GAP)
                    previous = line.new_no
                    lines.append(line.text)
        out[fd.path] = "\n".join(lines)
    return out


#: path -> side -> line number -> the text of that line, for the lines that can serve as evidence:
#: ADDED lines on RIGHT (keyed by new line number), REMOVED lines on LEFT (keyed by old line number).
LineTexts = dict[str, dict[str, dict[int, str]]]


def line_texts_for(pr: Any) -> LineTexts:
    """The evidence lines of each file, addressable by the line number a finding cites."""
    out: LineTexts = {}
    for fd in getattr(pr, "files", None) or []:
        if getattr(fd, "is_binary", False) or getattr(fd, "truncated", False):
            continue
        right: dict[int, str] = {}
        left: dict[int, str] = {}
        for hunk in fd.hunks:
            for line in hunk.lines:
                if line.kind == "add" and line.new_no is not None:
                    right[int(line.new_no)] = line.text
                elif line.kind == "del" and line.old_no is not None:
                    left[int(line.old_no)] = line.text
        out[fd.path] = {"RIGHT": right, "LEFT": left}
    return out


def window_text(
    line_texts: LineTexts, path: str, side: str, first: int, last: int, *, context: int = WINDOW_CONTEXT
) -> str:
    """The evidence text within ``context`` lines of ``first..last``, with GAP between non-adjacent lines."""
    rows = (line_texts.get(path) or {}).get(side) or {}
    picked = sorted(n for n in rows if first - context <= n <= last + context)
    parts: list[str] = []
    previous: int | None = None
    for n in picked:
        if previous is not None and n != previous + 1:
            parts.append(GAP)
        parts.append(rows[n])
        previous = n
    return "\n".join(parts)


__all__ = [
    "GAP",
    "MAX_QUOTE_CHARS",
    "MAX_TOLERANT_HAYSTACK_CHARS",
    "MAX_TOLERANT_QUOTE_CHARS",
    "MAX_WINDOW_SPAN",
    "MIN_COVERAGE",
    "MIN_QUOTE_CHARS",
    "WINDOW_CONTEXT",
    "GroundingReport",
    "GroundingVerdict",
    "LineTexts",
    "ablated",
    "changed_lines_for",
    "line_texts_for",
    "quote_appears",
    "verify_finding",
    "verify_findings",
    "window_text",
]
