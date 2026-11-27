"""Deterministic analyzers.

These run FIRST, before any model call, and are never skipped. That ordering is deliberate: an
analyzer needs no key, no network and no sandbox, so when the model or the sandbox is unavailable
the run still produces findings instead of nothing. It is the difference between "degraded" and
"useless".
"""

from vigil.analyzers.base import AnalyzerResult, find_added_lines, iter_added
from vigil.analyzers.paths import ProtectedPathAnalyzer
from vigil.analyzers.secrets import SecretAnalyzer
from vigil.analyzers.security import SecurityAnalyzer
from vigil.analyzers.size import SizeAnalyzer

__all__ = [
    "AnalyzerResult",
    "ProtectedPathAnalyzer",
    "SecretAnalyzer",
    "SizeAnalyzer",
    "default_analyzers",
    "find_added_lines",
    "iter_added",
]


def default_analyzers() -> list[object]:
    """The analyzers a run uses unless a caller supplies its own."""
    return [SecretAnalyzer(), SecurityAnalyzer(), ProtectedPathAnalyzer(), SizeAnalyzer()]
