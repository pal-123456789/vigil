"""Shared analyzer plumbing.

An analyzer looks only at what the pull request *adds*. A pre-existing problem is not this change's
problem, and reporting it would train a reviewer to ignore the agent.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from vigil.models import Finding, PRSnapshot


@dataclass
class AnalyzerResult:
    """What an analyzer produced, plus why it produced nothing if it did not."""

    name: str
    findings: list["Finding"] = field(default_factory=list)
    status: str = "ok"
    detail: str = ""

    @property
    def count(self) -> int:
        return len(self.findings)


def iter_added(pr: "PRSnapshot") -> Iterator[tuple[str, int, str]]:
    """Yield ``(path, new_line_number, text)`` for every added line in the diff.

    Only ``add`` lines: a finding on a deleted line cannot be anchored to the new file, and one on
    an unchanged line is not this pull request's doing.
    """
    for fd in pr.files or []:
        if fd.is_binary or fd.truncated:
            continue
        for hunk in fd.hunks:
            for line in hunk.lines:
                if line.kind == "add" and line.new_no is not None:
                    yield fd.path, line.new_no, line.text


def find_added_lines(pr: "PRSnapshot", *needles: str) -> list[tuple[str, int, str]]:
    """Added lines containing any of *needles* (case-sensitive). A test convenience."""
    out: list[tuple[str, int, str]] = []
    for path, no, text in iter_added(pr):
        if any(n in text for n in needles):
            out.append((path, no, text))
    return out


def make_finding(
    *,
    category: str,
    severity: str,
    path: str,
    line: int,
    title: str,
    rationale: str,
    rule_id: str,
    source: str = "analyzer",
    confidence: float = 0.9,
    evidence: str = "",
    autofixable: bool = False,
) -> Any:
    """Build a :class:`Finding` with the fields the model requires.

    Read the model first: it is frozen, forbids extra fields, and several fields are required.
    """
    from vigil.util.ids import finding_id, fingerprint

    fp = fingerprint(category, path, line, title.lower())
    return {
        "id": finding_id(fp),
        "fingerprint": fp,
        "source": source,
        "analyzer": rule_id.split("-")[0].lower(),
        "category": category,
        "severity": severity,
        "path": path,
        "line": line,
        "end_line": None,
        "side": "RIGHT",
        "title": title,
        "rationale": rationale,
        "evidence_quote": evidence[:400],
        "suggested_fix": None,
        "confidence": confidence,
        "grounded": True,
        "refs": [],
        "autofixable": autofixable,
        "rule_id": rule_id,
        "extra": {},
        "objective": "",
        "merged_from": [],
        "anchor": "exact",
        "critique": "n/a",
    }
