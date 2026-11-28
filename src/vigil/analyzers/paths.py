"""Find changes that touch files a reviewer must see.

A change to CI configuration, a dependency lock file, a Dockerfile or an auth module is not
inherently wrong -- it is simply the class of change where a silent edit does the most damage. The
analyzer flags it so the review says so out loud.
"""

from __future__ import annotations

from fnmatch import fnmatch
from typing import TYPE_CHECKING, Any

from vigil.analyzers.base import AnalyzerResult, make_finding

if TYPE_CHECKING:
    from vigil.models import PRSnapshot
    from vigil.runtime import RunContext

#: Paths whose modification warrants an explicit mention in the review. The floor is enforced in
#: code: a repository configuration may ADD to this list but never remove from it.
PROTECTED_GLOBS: tuple[str, ...] = (
    ".github/workflows/*",
    ".github/actions/*",
    "Dockerfile*",
    "docker-compose*.yml",
    "*.lock",
    "requirements*.txt",
    "pyproject.toml",
    "setup.py",
    "setup.cfg",
    "Makefile",
    ".gitleaks.toml",
    ".pre-commit-config.yaml",
    "**/auth/*",
    "**/authn/*",
    "**/authz/*",
    "**/migrations/*",
    "**/settings.py",
    "**/config.py",
    "*.pem",
    "*.key",
)


def is_protected(path: str) -> str | None:
    """Return the glob that matched, or None."""
    for glob in PROTECTED_GLOBS:
        if fnmatch(path, glob) or fnmatch(path, glob.replace("**/", "")):
            return glob
    return None


class ProtectedPathAnalyzer:
    """Flag added or modified files that match a protected glob."""

    name = "paths"
    languages = frozenset()
    needs_sandbox = False

    async def run(self, pr: "PRSnapshot | None", ctx: "RunContext | None" = None, **_: Any) -> AnalyzerResult:
        if pr is None:
            return AnalyzerResult(name=self.name, status="skipped", detail="no pr")
        from pydantic import ValidationError

        from vigil.models import Finding

        findings: list[Any] = []
        for fd in pr.files or []:
            glob = is_protected(fd.path)
            if glob is None:
                continue
            try:
                findings.append(
                    Finding(
                        **make_finding(
                            category="security",
                            severity="medium",
                            path=fd.path,
                            line=1 if not fd.hunks else max(1, fd.hunks[0].new_start),
                            title=f"Change touches a protected path ({glob})",
                            rationale=(
                                f"`{fd.path}` matches `{glob}`. Changes here alter how the project builds, "
                                "tests or authenticates, so they deserve a human read even when the diff "
                                "is small."
                            ),
                            rule_id="A-PATH-PROTECTED",
                            confidence=0.85,
                        )
                    )
                )
            except ValidationError:
                continue
        return AnalyzerResult(name=self.name, findings=findings)
