"""Identifiers: run ids, call ids, finding ids.

MOD-00 §1. Run ids are Crockford base32 (no I, L, O, U), time-sortable, 80 random bits.
"""

from __future__ import annotations

import hashlib
import re
import secrets

_CROCKFORD = "0123456789abcdefghjkmnpqrstvwxyz"
_RUN_RE = re.compile(r"^r_[0-9a-hjkmnp-tv-z]{16}$")
_CALL_RE = re.compile(r"^c_[0-9]{4}$")
_FINDING_RE = re.compile(r"^f_[0-9a-f]{12}$")


def new_run_id(ms: int, rnd: bytes | None = None) -> str:
    """``r_`` + 16 Crockford chars: 5 time chars (seconds) then 11 random chars (55 bits)."""
    rnd = secrets.token_bytes(8) if rnd is None else rnd
    secs = ms // 1000
    out: list[str] = []
    for i in range(5):
        out.append(_CROCKFORD[(secs >> (4 * (4 - i))) & 0x1F])
    acc = int.from_bytes(rnd, "big")
    for i in range(11):
        out.append(_CROCKFORD[(acc >> (5 * (10 - i))) & 0x1F])
    return "r_" + "".join(out)


def call_id(n: int) -> str:
    """``c_0007`` — run-local, zero-padded to 4 digits."""
    return f"c_{n:04d}"


def finding_id(fingerprint: str) -> str:
    """``f_`` + first 12 hex of sha256(fingerprint)."""
    return "f_" + hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()[:12]


def fingerprint(category: str, path: str, line: int, normalized_title: str) -> str:
    """``"{category}|{path}|{line}|{normalized_title}"`` (MOD-00 §1)."""
    return f"{category}|{path}|{line}|{normalized_title}"


def is_run_id(value: str) -> bool:
    return bool(_RUN_RE.match(value))


def is_call_id(value: str) -> bool:
    return bool(_CALL_RE.match(value))


def is_finding_id(value: str) -> bool:
    return bool(_FINDING_RE.match(value))


__all__ = ["call_id", "finding_id", "fingerprint", "is_call_id", "is_finding_id", "is_run_id", "new_run_id"]
