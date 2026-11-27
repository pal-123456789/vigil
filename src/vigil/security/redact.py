"""Redaction (MOD-12). Runs BEFORE hashing, so verification never needs a secret.

A trace is readable by a judge and committed to a public repo. Anything key-shaped must therefore
be replaced by a stable fingerprint: stable so the chain stays verifiable, a fingerprint so the
value itself is unrecoverable.
"""

from __future__ import annotations

import re
from typing import Any

#: Patterns replaced by ``[REDACTED:<name>:<fp8>]``. Ordered; the first match wins per span.
PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("key", re.compile(r"\b(?:pt|sk|rk)_(?:live|test)_[A-Za-z0-9]{16,}\b")),
    ("anthropic", re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{16,}\b")),
    ("github", re.compile(r"\b(?:gh[pousr]|github_pat)_[A-Za-z0-9_]{20,}\b")),
    ("aws", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("slack", re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\b")),
    ("pem", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----")),
    ("bearer", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=\-]{20,}")),
    ("env", re.compile(r"(?im)^\s*([A-Z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD)[A-Z0-9_]*)\s*=\s*(\S+)")),
)

#: Field names whose values are replaced wholesale, whatever they look like.
SECRET_FIELD_NAMES = frozenset(
    {
        "api_key",
        "apikey",
        "token",
        "access_token",
        "refresh_token",
        "secret",
        "password",
        "private_key",
        "authorization",
        "auth",
        "cookie",
        "set_cookie",
        "operator_key",
        "webhook_secret",
        "client_secret",
        "adaption_api_key",
        "github_token",
    }
)

_FP_LEN = 8


def _fp(value: str) -> str:
    import hashlib

    return hashlib.sha256(value.encode("utf-8", "replace")).hexdigest()[:_FP_LEN]


def redact_text(text: str) -> str:
    """Replace every secret-shaped span with a stable marker."""
    if not text:
        return text
    out = text
    for name, pattern in PATTERNS:
        if name == "env":
            out = pattern.sub(lambda m: f"{m.group(1)}=[REDACTED:env:{_fp(m.group(2))}]", out)
        else:
            out = pattern.sub(lambda m, n=name: f"[REDACTED:{n}:{_fp(m.group(0))}]", out)
    return out


def redact_obj(value: Any, *, key: str = "") -> Any:
    """Recursively redact a structure. Dict keys named like secrets lose their values."""
    if isinstance(value, dict):
        return {
            k: (
                f"[REDACTED:field:{_fp(str(v))}]"
                if str(k).lower() in SECRET_FIELD_NAMES
                else redact_obj(v, key=str(k))
            )
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact_obj(v, key=key) for v in value]
    if isinstance(value, str):
        return redact_text(value)
    return value


class Redactor:
    """The object the trace writer holds."""

    def redact_text(self, text: str) -> str:
        return redact_text(text)

    def redact_obj(self, value: Any) -> Any:
        return redact_obj(value)


__all__ = ["PATTERNS", "SECRET_FIELD_NAMES", "Redactor", "redact_obj", "redact_text"]
