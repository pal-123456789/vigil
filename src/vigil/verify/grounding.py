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


def quote_appears(quote: str, haystack: str) -> bool:
    """True when enough of ``quote`` appears in ``haystack``.

    Coverage rather than equality: a model may quote two lines joined, or elide the middle of a long
    one. Requiring the whole string would reject honest findings; requiring nothing would accept
    inventions. The threshold is a deliberate middle.
    """
    q = _normalise(quote)
    if len(q) < MIN_QUOTE_CHARS:
        # Too short to be evidence of anything; do not let it vouch for a finding.
        return False
    if len(q) > MAX_QUOTE_CHARS:
        # Bounded: the comparison cost grows with the quote, and a model can send anything.
        q = q[:MAX_QUOTE_CHARS]
    h = _normalise(haystack)
    if q in h:
        return True
    # Longest common run of characters, measured on the quote's own characters.
    need = max(MIN_QUOTE_CHARS, int(len(q) * MIN_COVERAGE))
    longest = _longest_common_run(q, h)
    return longest >= need


#: A quote longer than this is not evidence, it is a paste. Bounded because the comparison cost
#: grows with it and a model can send anything.
MAX_QUOTE_CHARS = 2_000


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
) -> GroundingVerdict:
    """Check one finding against the diff."""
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

    haystack = changed_lines.get(finding.path, "")
    if not quote_appears(finding.evidence_quote, haystack):
        return GroundingVerdict(False, "quote_not_found", f"quote from {finding.path}:{finding.line}")
    return GroundingVerdict(True)


def verify_findings(
    findings: list["Finding"],
    index: "CommentableIndex | None",
    *,
    changed_lines: dict[str, str] | None = None,
) -> GroundingReport:
    """Split findings into kept and rejected-with-a-reason. Never raises."""
    report = GroundingReport()
    for finding in findings:
        try:
            verdict = verify_finding(finding, index, changed_lines=changed_lines)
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
        for hunk in fd.hunks:
            for line in hunk.lines:
                # ADDED lines only. This file's own docstring said so and the code did not:
                # with `ctx` included, an untouched line from another hunk marked a finding on
                # new code as grounded -- the exact failure this module exists to prevent.
                if line.kind == "add":
                    lines.append(line.text)
        out[fd.path] = "\n".join(lines)
    return out


__all__ = [
    "MAX_QUOTE_CHARS",
    "MIN_COVERAGE",
    "MIN_QUOTE_CHARS",
    "GroundingReport",
    "GroundingVerdict",
    "changed_lines_for",
    "quote_appears",
    "verify_finding",
    "verify_findings",
]
