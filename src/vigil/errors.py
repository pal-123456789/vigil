"""Vigil error taxonomy.

Every error subclasses :class:`VigilError`. Implemented at H0 for marker M0.

Invariants that callers rely on:

* :class:`Cancelled` is never retried and is never swallowed.
* :class:`PermanentError` is never retried.
* :class:`TransientError` is retried with full jitter (LLM 4 attempts, GitHub 3).
* :class:`SchemaError` gets exactly one repair re-ask, then degrades.
"""

from __future__ import annotations

from typing import Any


class VigilError(Exception):
    """Base class for every Vigil error."""

    def __init__(self, message: str = "") -> None:
        super().__init__(message)
        self.message = message

    def __str__(self) -> str:  # pragma: no cover - trivial
        return self.message or self.__class__.__name__


# --------------------------------------------------------------------------- #
# control-flow errors                                                         #
# --------------------------------------------------------------------------- #
class Cancelled(VigilError):
    """The kill switch fired. Never retried, never swallowed."""

    def __init__(self, reason: str = "cancelled", channel: str = "unknown") -> None:
        super().__init__(f"cancelled: {reason}")
        self.reason = reason
        self.channel = channel


class BudgetExhausted(VigilError):
    """A hard cap would be exceeded. Structural, checked before dispatch."""

    def __init__(self, cap: str, message: str = "") -> None:
        super().__init__(message or f"budget exhausted: {cap}")
        self.cap = cap


class PolicyDenied(VigilError):
    """The policy engine refused the call."""

    def __init__(self, rule_id: str, reason: str = "") -> None:
        super().__init__(reason or f"denied by {rule_id}")
        self.rule_id = rule_id
        self.reason = reason


class HeadMoved(VigilError):
    """The pull request head sha changed under the run."""

    def __init__(self, expected: str = "", actual: str = "") -> None:
        super().__init__(f"head moved: expected {expected[:8]} got {actual[:8]}")
        self.expected = expected
        self.actual = actual


class InvariantViolation(VigilError):
    """A design invariant broke. Always a bug, never a user error."""

    def __init__(self, invariant: str, message: str = "") -> None:
        super().__init__(message or f"invariant violated: {invariant}")
        self.invariant = invariant


# --------------------------------------------------------------------------- #
# recoverable / non-recoverable                                              #
# --------------------------------------------------------------------------- #
class TransientError(VigilError):
    """Retryable. ``retry_after`` (seconds) is a floor for the backoff."""

    def __init__(
        self,
        dep: str,
        status: int | None = None,
        message: str = "",
        *,
        retry_after: float | None = None,
        retryable: bool = True,
    ) -> None:
        super().__init__(message or f"transient {dep}" + (f" {status}" if status else ""))
        self.dep = dep
        self.status = status
        self.retry_after = retry_after
        self.retryable = retryable


class RateLimited(TransientError):
    """A rate limit, with the flavour that GitHub distinguishes."""

    def __init__(
        self,
        dep: str,
        primary: bool = False,
        *,
        retry_after_s: float | None = None,
        resource: str = "core",
        message: str = "",
    ) -> None:
        super().__init__(dep, 403, message or f"rate limited ({resource})", retry_after=retry_after_s)
        self.primary = primary
        self.resource = resource
        self.retry_after_s = retry_after_s


class Ambiguous(TransientError):
    """A write's outcome is unknown (read timeout after send). Reconcile, never blind-retry."""

    #: An ambiguous WRITE must never be retried blindly: the first attempt may have landed, so a second
    #: one duplicates it. That is what `reconcile` exists for. This flag is the enforcement -- the
    #: docstring said "never blind-retry" while the class inherited `retryable=True`, so the behaviour
    #: and the prose disagreed and the behaviour won. `reliability/retry.py` honours this flag.
    def __init__(self, dep: str, method: str = "", route: str = "") -> None:
        # `retryable=False` is passed rather than declared, because the parent's `__init__` sets it on
        # the instance and a class attribute would be shadowed. That shadowing is exactly why the
        # docstring and the behaviour had drifted apart.
        super().__init__(dep, None, f"ambiguous write {method} {route}", retryable=False)
        self.method = method
        self.route = route


class SealedError(RuntimeError):
    """The trace is sealed; appending would invalidate the seal.

    ONE class, in L0, because it was two: `events.SealedError` and `trace.writer.SealedError`, both
    `RuntimeError`, both exported, and only the second ever raised. Anything catching the first would
    have missed the real error -- a latent trap rather than an active bug, which is the worst kind to
    leave in an error taxonomy. It lives here because `errors` is the only module both may import.
    """


class PermanentError(VigilError):
    """Never retried."""

    def __init__(self, dep: str, status: int | str | None = None, message: str = "") -> None:
        detail = f" {status}" if status is not None else ""
        super().__init__(message or f"permanent {dep}{detail}")
        self.dep = dep
        self.status = status


class SchemaError(VigilError):
    """Model output failed validation. Exactly one repair re-ask, then degrade."""

    def __init__(self, errors: Any = None, message: str = "") -> None:
        super().__init__(message or "schema error")
        self.errors = errors


class RefusalError(VigilError):
    """The model refused. Never retried; the category drives quarantine."""

    def __init__(self, category: str, *, request_id: str | None = None, usage: Any = None) -> None:
        super().__init__(f"refusal: {category}")
        self.category = category
        self.request_id = request_id
        self.usage = usage


class CassetteMiss(VigilError):
    """A replay had no recording for this request. Honest, never silent."""

    def __init__(self, key: str, *, reason: str = "miss", nearest: Any = None) -> None:
        super().__init__(f"cassette {reason}: {key}")
        self.key = key
        self.reason = reason
        self.nearest = nearest


class CassetteCorrupt(VigilError):
    """A cassette file failed its footer digest or could not be parsed."""

    def __init__(self, path: str, detail: str = "") -> None:
        super().__init__(f"cassette corrupt: {path} {detail}".strip())
        self.path = path


class SandboxUnavailable(VigilError):
    """No usable sandbox (Docker down, image missing, repo too large)."""

    def __init__(self, reason: str, message: str = "") -> None:
        super().__init__(message or f"sandbox unavailable: {reason}")
        self.reason = reason


class Unsafe(VigilError):
    """A safety check tripped (canary, unsafe path, unconfined head code)."""

    def __init__(self, reason: str) -> None:
        super().__init__(f"unsafe: {reason}")
        self.reason = reason


class DegradedError(VigilError):
    """A capability was lost; the run continues honestly with a banner."""

    def __init__(self, dep: str, why: str) -> None:
        super().__init__(f"degraded {dep}: {why}")
        self.dep = dep
        self.why = why


class DeadlineExceeded(TransientError):
    """The run's wall-clock deadline passed. Deliberately not retryable."""

    def __init__(self, where: str) -> None:
        super().__init__("deadline", None, f"deadline exceeded: {where}", retryable=False)
        self.where = where


class EntryTooLarge(PermanentError):
    """Webhook body exceeded the size cap."""

    def __init__(self, limit: int, actual: int) -> None:
        super().__init__("trigger", 413, f"payload {actual} > {limit} bytes")
        self.limit = limit
        self.actual = actual


class DeepLinkNotAllowed(PermanentError):
    """A redirect target fell outside the allowlist."""

    def __init__(self, url: str) -> None:
        super().__init__("fetch", None, f"redirect not allowed: {url}")
        self.url = url


class AuthError(PermanentError):
    """Credentials missing, refused or expired without a refresh path."""

    def __init__(self, dep: str, code: str) -> None:
        super().__init__(dep, None, f"auth {code}")
        self.code = code


class ConfigError(PermanentError):
    """Configuration is unusable. Refused at startup, never mid-run."""

    def __init__(self, key: str, why: str) -> None:
        super().__init__("config", None, f"config {key}: {why}")
        self.key = key
        self.why = why


class StoreBusy(TransientError):
    """SQLite could not take the write lock within the busy timeout."""

    def __init__(self, attempts: int) -> None:
        super().__init__("store", None, f"store busy after {attempts} attempts")
        self.attempts = attempts


class StoreTooNew(InvariantViolation):
    """The database schema is newer than this build understands."""

    def __init__(self, found: int, known: int) -> None:
        super().__init__("store_too_new", f"schema v{found} > supported v{known}")
        self.found = found
        self.known = known


__all__ = [
    "Ambiguous",
    "AuthError",
    "BudgetExhausted",
    "Cancelled",
    "CassetteCorrupt",
    "CassetteMiss",
    "ConfigError",
    "DeadlineExceeded",
    "DeepLinkNotAllowed",
    "DegradedError",
    "EntryTooLarge",
    "HeadMoved",
    "InvariantViolation",
    "PermanentError",
    "PolicyDenied",
    "RateLimited",
    "RefusalError",
    "SandboxUnavailable",
    "SchemaError",
    "SealedError",
    "StoreBusy",
    "StoreTooNew",
    "TransientError",
    "Unsafe",
    "VigilError",
]
