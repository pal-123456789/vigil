"""Ground-truth scoring for a review (MOD-12 §5).

Two numbers matter, and they pull in opposite directions:

* **recall** -- of the defects that ARE there, how many did it find? A review that finds nothing is
  useless however cautious it is.
* **precision** -- of the findings it published, how many are real? A review that reports everything
  is worse than useless, because a human has to disprove each comment and stops reading.

A single "accuracy" number hides that trade, so both are reported, with the misses and the false
positives named. A match is by `rule_id`, or by `path` and `line` when the expected item names a
place but no rule -- a model finding has no rule id to compare.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

#: Where the ground truth lives, relative to the repository root.
EXPECTED_REL = Path("fixtures") / "expected.json"


@dataclass(frozen=True)
class ExpectedItem:
    """One defect that is known to be present."""

    id: str
    path: str = ""
    line: int | None = None
    rule_id: str = ""
    severity: str = ""
    category: str = ""
    why: str = ""

    def matches(self, finding: Any) -> bool:
        """A finding hits this item by rule id, or by location when no rule is named."""
        got_rule = str(getattr(finding, "rule_id", "") or "")
        if self.rule_id and got_rule == self.rule_id:
            return True
        if not self.rule_id and self.path:
            same_path = str(getattr(finding, "path", "") or "") == self.path
            if self.line is None:
                return same_path
            return same_path and int(getattr(finding, "line", 0) or 0) == int(self.line)
        # A rule id was named but the finding came from the model and cites the same place: count it,
        # because the defect WAS found -- only the labeller differs.
        if self.path and str(getattr(finding, "path", "") or "") == self.path:
            got_line = int(getattr(finding, "line", 0) or 0)
            if self.line is not None and got_line == int(self.line):
                return True
        return False


@dataclass
class FixtureScore:
    """One fixture's outcome."""

    name: str
    expected: int = 0
    found: int = 0
    published: int = 0
    hits: int = 0
    missed: list[str] = field(default_factory=list)
    spurious: list[str] = field(default_factory=list)
    #: Findings that hit an expected defect ALREADY hit by an earlier finding. Kept apart from
    #: `spurious`, because redundancy is not the same as noise: two tools finding one defect means both
    #: were right, and counting the second as a false positive understates the agent.
    duplicate: list[str] = field(default_factory=list)
    note: str = ""
    error: str = ""

    @property
    def correct(self) -> int:
        """Findings that were right: a hit, or a second sighting of a defect already hit.

        Counting only `hits` made precision understate a run in which two tools both found the
        same real defect -- the second was listed as a duplicate and then scored as if wrong.
        """
        return self.hits + len(self.duplicate)

    @property
    def precision(self) -> float:
        return self.correct / self.published if self.published else 1.0

    @property
    def recall(self) -> float:
        return self.hits / self.expected if self.expected else 1.0

    @property
    def exact(self) -> bool:
        """True when every expected defect was found and nothing spurious was published."""
        return not self.missed and not self.spurious and not self.error


@dataclass
class ScoreReport:
    """Every fixture, with the totals the README quotes."""

    fixtures: list[FixtureScore] = field(default_factory=list)

    @property
    def expected(self) -> int:
        return sum(f.expected for f in self.fixtures)

    @property
    def hits(self) -> int:
        return sum(f.hits for f in self.fixtures)

    @property
    def published(self) -> int:
        return sum(f.published for f in self.fixtures)

    @property
    def spurious(self) -> int:
        return sum(len(f.spurious) for f in self.fixtures)

    @property
    def duplicates(self) -> int:
        return sum(len(f.duplicate) for f in self.fixtures)

    @property
    def recall(self) -> float:
        return self.hits / self.expected if self.expected else 1.0

    @property
    def correct(self) -> int:
        return sum(f.correct for f in self.fixtures)

    @property
    def precision(self) -> float:
        return self.correct / self.published if self.published else 1.0

    def render(self) -> str:
        lines: list[str] = []
        lines.append(f"score {self.hits} of {self.expected} expected defects")
        lines.append(f"  recall    {self.recall:6.1%}  ({self.hits}/{self.expected} found)")
        lines.append(
            f"  precision {self.precision:6.1%}  ({self.correct}/{self.published} published were real)"
        )
        lines.append("")
        for f in self.fixtures:
            mark = "exact" if f.exact else "imperfect"
            extra = f", {len(f.duplicate)} duplicate" if f.duplicate else ""
            lines.append(
                f"  {f.name:<10} {f.hits}/{f.expected} found, {len(f.spurious)} spurious{extra}  [{mark}]"
            )
            if f.note:
                lines.append(f"      note: {f.note}")
            if f.error:
                lines.append(f"      ERROR: {f.error}")
            for m in f.missed:
                lines.append(f"      MISSED: {m}")
            for s in f.spurious:
                lines.append(f"      SPURIOUS: {s}")
            for dup in f.duplicate:
                lines.append(f"      also found (same defect, another tool): {dup}")
        return "\n".join(lines)


def load_expected(root: Path | None = None) -> dict[str, dict[str, Any]]:
    """Read the ground truth, keyed by fixture name.

    Two sources, deliberately:

    * ``fixtures/expected.json`` -- the original shared catalogue;
    * ``fixtures/<name>/expected.json`` -- a PER-FIXTURE fragment.

    The fragment exists so that adding a fixture is a self-contained change. Growing the corpus used to
    mean editing one shared file, which is exactly the kind of edit two people cannot make at once: every
    addition rewrote the same array, so concurrent work collided and a bad merge silently dropped a
    fixture from the catalogue while its directory still existed. A fixture now owns its own ground truth
    next to its own diff.

    A fragment wins over the shared entry for the same name, because the fragment sits beside the fixture
    it describes and is the more specific statement. That is stated rather than left to file order.
    """
    base = Path(root) if root is not None else Path(__file__).resolve().parents[3]
    out: dict[str, dict[str, Any]] = {}

    path = base / EXPECTED_REL
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
        for entry in data.get("fixtures", []):
            name = str(entry.get("name", ""))
            if name:
                out[name] = entry

    fixtures_dir = base / "fixtures"
    if fixtures_dir.is_dir():
        for fragment in sorted(fixtures_dir.glob("*/expected.json")):
            try:
                payload = json.loads(fragment.read_text(encoding="utf-8"))
            except ValueError:
                # A malformed fragment must not take the whole corpus down: the other fixtures still
                # score, and the broken one simply has no labels rather than the run crashing.
                continue
            entries = payload if isinstance(payload, list) else [payload]
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                name = str(entry.get("name", ""))
                if name:
                    out[name] = entry
    return out


def score_findings(
    name: str,
    findings: list[Any],
    expected: list[ExpectedItem],
    *,
    note: str = "",
) -> FixtureScore:
    """Compare what was published against what is known to be there."""
    out = FixtureScore(name=name, expected=len(expected), published=len(findings), note=note)
    remaining = list(expected)
    for finding in findings:
        where = f"{getattr(finding, 'path', '?')}:{getattr(finding, 'line', '?')}"
        label = f"{getattr(finding, 'rule_id', '?')} {where} {str(getattr(finding, 'title', ''))[:40]}"
        hit = next((e for e in remaining if e.matches(finding)), None)
        if hit is not None:
            remaining.remove(hit)
            out.hits += 1
            continue
        # Already found? Then this is a second sighting of a real defect, not a false positive.
        if any(e.matches(finding) for e in expected):
            out.duplicate.append(label)
            continue
        out.spurious.append(label)
    out.missed = [f"{e.id} ({e.path}:{e.line} {e.rule_id})".strip() for e in remaining]
    return out


def _item(raw: dict[str, Any]) -> ExpectedItem:
    return ExpectedItem(
        id=str(raw.get("id", "")),
        path=str(raw.get("path", "")),
        line=int(raw["line"]) if raw.get("line") is not None else None,
        rule_id=str(raw.get("rule_id", "")),
        severity=str(raw.get("severity", "")),
        category=str(raw.get("category", "")),
        why=str(raw.get("why", "")),
    )


__all__ = [
    "EXPECTED_REL",
    "ExpectedItem",
    "FixtureScore",
    "ScoreReport",
    "load_expected",
    "score_findings",
]
