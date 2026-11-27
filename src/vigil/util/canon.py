"""Canonical JSON — profile ``vigil-canon/2``.

This module is the root of every digest in Vigil: the trace hash chain, the seal, the
attestation, the cassette key and the finding fingerprint all serialize through :func:`canon`.
If two runs of the same inputs produce different bytes here, byte-identical replay is a lie.

Profile (MOD-00 §12 REVIEW R10, which supersedes the earlier ``vigil-jcs/1`` wording):

* ``json.dumps(to_jsonable(x), sort_keys=True, separators=(",", ":"), ensure_ascii=False,
  allow_nan=False)`` encoded as UTF-8.
* Floats are rounded to 6 decimal places *inside* ``to_jsonable`` and never appear as
  ``NaN``/``Infinity``.
* ``-0.0`` becomes ``0.0``. Lone surrogates become U+FFFD.
* Keys must be ``str``; anything else raises :class:`CanonError`.
* No RFC 8785 float formatter and no UTF-16 key sort: keys are ASCII identifiers by
  convention, so code-point order is sufficient and CPython's float ``repr`` is stable.
* Cross-language verifiers are explicitly out of scope.
"""

from __future__ import annotations

import datetime as _dt
import enum
import hashlib
import json
import math
from decimal import Decimal
from pathlib import Path
from typing import Any

CANON_ID = "vigil-canon/2"
_FLOAT_DP = 6


class CanonError(ValueError):
    """A value cannot be canonicalised. Always a programming error, never input data."""


def _scrub_surrogates(text: str) -> str:
    """Replace lone surrogates with U+FFFD; they cannot be encoded as UTF-8."""
    if not any(0xD800 <= ord(ch) <= 0xDFFF for ch in text):
        return text
    return "".join("\ufffd" if 0xD800 <= ord(ch) <= 0xDFFF else ch for ch in text)


def _round_float(value: float) -> float:
    if math.isnan(value) or math.isinf(value):
        raise CanonError(f"non-finite float cannot be canonicalised: {value!r}")
    if value == 0.0:
        return 0.0  # collapses -0.0 as well
    out = round(value, _FLOAT_DP)
    return 0.0 if out == 0.0 else out


def to_jsonable(value: Any) -> Any:
    """Convert *value* into a JSON-safe structure obeying the profile's numeric rules.

    Order matters: ``Decimal`` is quantised to 6 dp before conversion so that money never
    drifts when it crosses into an event payload.
    """
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return _round_float(value)
    if isinstance(value, Decimal):
        return _round_float(float(value.quantize(Decimal("0.000001"))))
    if isinstance(value, str):
        return _scrub_surrogates(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        raise CanonError("bytes are not canonicalisable; encode them first")
    if isinstance(value, enum.Enum):
        return to_jsonable(value.value)
    if isinstance(value, (_dt.datetime, _dt.date, _dt.time)):
        return _scrub_surrogates(value.isoformat())
    if isinstance(value, Path):
        return value.as_posix()
    if isinstance(value, (set, frozenset)):
        # sorted for determinism; members must themselves be canonicalisable
        return [to_jsonable(item) for item in sorted(value, key=lambda i: str(i))]
    if isinstance(value, (list, tuple)):
        return [to_jsonable(item) for item in value]
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise CanonError(f"object keys must be str, got {type(key).__name__}")
            out[_scrub_surrogates(key)] = to_jsonable(item)
        return out
    if hasattr(value, "model_dump"):
        return to_jsonable(value.model_dump(mode="json"))
    raise CanonError(f"cannot canonicalise {type(value).__name__}")


def canon(value: Any) -> bytes:
    """Serialise *value* to canonical UTF-8 bytes. Deterministic for equal inputs."""
    try:
        return json.dumps(
            to_jsonable(value),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    except CanonError:
        raise
    except (TypeError, ValueError) as exc:  # pragma: no cover - defensive
        raise CanonError(str(exc)) from exc


def canon_str(value: Any) -> str:
    """``canon`` as text, for places that need a string (never for hashing)."""
    return canon(value).decode("utf-8")


def sha256_hex(data: bytes | str) -> str:
    """Lowercase hex SHA-256 of *bytes* (or the UTF-8 encoding of *str*)."""
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def digest_of(value: Any) -> str:
    """SHA-256 of the canonical form of *value* — used for redacted request digests."""
    return sha256_hex(canon(value))


def round6(value: float) -> float:
    """The profile's rounding, exposed for tests and for the budget layer."""
    return _round_float(value)


__all__ = [
    "CANON_ID",
    "CanonError",
    "canon",
    "canon_str",
    "digest_of",
    "round6",
    "sha256_hex",
    "to_jsonable",
]
