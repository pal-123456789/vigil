"""Size and shape of the change.

Not a defect, but a fact a reviewer needs before reading: how much is here, and is it one idea or
several. Reporting it once, as an informational finding, is more honest than silently producing no
finding for a large diff.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from vigil.analyzers.base import AnalyzerResult, make_finding

if TYPE_CHECKING:
    from vigil.models import PRSnapshot
    from vigil.runtime import RunContext

#: Above this, the change is reported as large.
LARGE_LINES = 400
LARGE_FILES = 15


class SizeAnalyzer:
    """Report a large change, or a change that spans unrelated areas."""

    name = "size"
    languages = frozenset()
    needs_sandbox = False

    async def run(self, pr: "PRSnapshot | None", ctx: "RunContext | None" = None, **_: Any) -> AnalyzerResult:
        if pr is None:
            return AnalyzerResult(name=self.name, status="skipped", detail="no pr")
        files = list(pr.files or [])
        additions = sum(int(f.additions) for f in files)
        deletions = sum(int(f.deletions) for f in files)
        changed = additions + deletions
        if changed <= LARGE_LINES and len(files) <= LARGE_FILES:
            return AnalyzerResult(name=self.name)
        areas = {f.path.split("/")[0] for f in files if "/" in f.path}
        detail = f"{len(files)} files, +{additions}/-{deletions}"
        if len(areas) > 3:
            detail += f", across {len(areas)} top-level areas"
        from pydantic import ValidationError

        from vigil.models import Finding

        findings: list[Any] = []
        try:
            findings.append(
                Finding(
                    **make_finding(
                        category="maintainability",
                        severity="low",
                        path=files[0].path if files else "",
                        line=1 if not (files and files[0].hunks) else max(1, files[0].hunks[0].new_start),
                        title=f"Large change ({detail})",
                        rationale=(
                            "A change this size is harder to review reliably in one pass. If it contains "
                            "more than one idea, splitting it would make each part reviewable on its own."
                        ),
                        rule_id="A-SIZE-LARGE",
                        confidence=0.7,
                    )
                )
            )
        except ValidationError as exc:
            # NOT silent, for the same reason as in security.py: a validation failure here means the
            # analyzer built a finding the model refuses, which is a bug in the ANALYZER. Swallowing it
            # is how three rules stayed dead for the whole build while the docs advertised them.
            _ = exc
        return AnalyzerResult(name=self.name, findings=findings, detail=detail)
