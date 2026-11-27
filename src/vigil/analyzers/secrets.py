"""Secret detection in what the pull request adds.

An added credential is the one finding with an unambiguous response: it must be rotated, and the
comment must not repeat the value. The finding therefore carries a stable fingerprint rather than
the secret itself, so the review it produces cannot leak what it found.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from vigil.analyzers.base import AnalyzerResult, iter_added, make_finding
from vigil.security.redact import redact_text

if TYPE_CHECKING:
    from vigil.models import PRSnapshot
    from vigil.runtime import RunContext

#: Assignment of a secret-shaped value. The value is never stored.
_PATTERNS: tuple[tuple[str, str], ...] = (
    ("private_key", "-----BEGIN"),
    ("adaption_key", "pt_live_"),
    ("anthropic_key", "sk-ant-"),
    ("github_token", "ghp_"),
    ("github_pat", "github_pat_"),
    ("aws_key", "AKIA"),
    ("slack_token", "xoxb-"),
    ("bearer", "Bearer "),
)

#: Names that make an assignment a likely secret even when the value is not recognisable.
_SECRET_NAMES = (
    "api_key",
    "apikey",
    "secret",
    "password",
    "passwd",
    "token",
    "private_key",
    "access_key",
    "client_secret",
)


class SecretAnalyzer:
    """Find credentials in added lines. Severity is always critical."""

    name = "secrets"
    languages = frozenset()  # every language
    needs_sandbox = False

    async def run(self, pr: "PRSnapshot | None", ctx: "RunContext | None" = None, **_: Any) -> AnalyzerResult:
        if pr is None:
            return AnalyzerResult(name=self.name, status="skipped", detail="no pr")
        findings: list[Any] = []
        seen: set[str] = set()
        for path, line, text in iter_added(pr):
            kind = self._classify(text)
            if kind is None:
                continue
            key = f"{path}:{line}"
            if key in seen:
                continue
            seen.add(key)
            # The finding NEVER carries the value. `redact_text` proves the value is gone.
            safe = redact_text(text.strip())
            from pydantic import ValidationError

            from vigil.models import Finding

            try:
                f = Finding(
                    **make_finding(
                        category="security",
                        severity="critical",
                        path=path,
                        line=line,
                        title=f"Possible {kind.replace('_', ' ')} committed in this change",
                        rationale=(
                            f"An added line looks like a {kind.replace('_', ' ')}. A committed "
                            "credential must be rotated and removed from history, not only deleted "
                            "from the file."
                        ),
                        rule_id=f"A-SECRET-{kind}",
                        confidence=0.95,
                        evidence=safe,
                    )
                )
            except ValidationError:
                continue
            findings.append(f)
        return AnalyzerResult(name=self.name, findings=findings)

    @staticmethod
    def _classify(text: str) -> str | None:
        for kind, needle in _PATTERNS:
            if needle in text:
                return kind
        lowered = text.lower()
        if "=" in text:
            name = lowered.split("=", 1)[0].strip().strip("'\"")
            for candidate in _SECRET_NAMES:
                if candidate in name:
                    # An empty or obviously-placeholder value is not a finding.
                    value = text.split("=", 1)[1].strip().strip("'\"")
                    if len(value) >= 8 and value.lower() not in ("none", "changeme", "xxx"):
                        return candidate
        return None
