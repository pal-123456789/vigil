"""Clocks: the single source of every timestamp in a Vigil run.

Contracts implemented here
--------------------------
* MOD-00 §1 "Timestamps": ``ts`` is UTC RFC 3339 with milliseconds and a literal
  ``Z`` (``2026-11-28T03:14:15.926Z``); ``mono_ns`` is ``time.monotonic_ns()``.
* MOD-00 §1 "Fixed clock": ``ts`` = ``"1970-01-01T00:00:00.000Z"`` + seq ms and
  ``mono_ns`` = ``seq * 1_000_000``, so two runs of the same inputs emit the same
  bytes (byte-identical replay).
* MOD-00 §5 "Protocols": ``Clock`` is the dependency-inversion seam with two
  implementations (``SystemClock``, ``FixedClock``).
* MOD-00 §12 (MOD-15 row, 21 Nov): ``Clock.sleep(s)``; under ``FixedClock`` the
  sleep advances the virtual timeline instead of blocking.
* MOD-00 §12 (MOD-01/12 durability row, 21 Nov): under ``FixedClock`` the writer
  zeroes ``duration_ms / latency_ms / duration_s / wall_s / sandbox_s``.

Budget and timeouts never read this seam: they use the real ``time.monotonic()``
so that enforcement is real even in a replay (MOD-01 §5.11).

``FixedClock`` semantics (MOD-00 §1 wins over MOD-01's off-by-one wording)
-------------------------------------------------------------------------
One counter drives both readings. ``now_iso()`` returns the base epoch plus the
current tick and advances the tick; ``mono_ns()`` reports the tick of the most
recent ``now_iso()`` (0 before the first one) and never advances it. So a writer
that calls ``now_iso()`` then ``mono_ns()`` once per event records, for event k::

    now_iso() at seq 0 -> "1970-01-01T00:00:00.000Z"   mono_ns() -> 0
    now_iso() at seq 1 -> "1970-01-01T00:00:00.001Z"   mono_ns() -> 1_000_000
    now_iso() at seq 2 -> "1970-01-01T00:00:00.002Z"   mono_ns() -> 2_000_000

which is exactly ``ts = base + seq ms`` and ``mono_ns = seq * 1_000_000``.
MOD-01 §5.11 says "``now_iso()`` returns ``... + k ms`` and increments ``k``;
``mono_ns()`` returns ``k * 1e6`` without incrementing ... so ``k == seq + 1``",
which makes ``mono_ns`` one tick ahead of the ``ts`` of the same event. That
reading is a known off-by-one against MOD-00 §1 and is not implemented.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol, runtime_checkable

__all__ = [
    "FIXED_CLOCK_ZEROED_FIELDS",
    "FIXED_CLOCK_ZEROED_TIMING_EXTRA",
    "FIXED_EPOCH_ISO",
    "ZEROED_TIMING_FIELDS",
    "Clock",
    "FixedClock",
    "SystemClock",
    "normalize_timing",
]

#: The zero of the virtual timeline used by ``FixedClock`` (MOD-00 §1).
FIXED_EPOCH_ISO = "1970-01-01T00:00:00.000Z"

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_NS_PER_MS = 1_000_000
_STAMP = "%Y-%m-%dT%H:%M:%S.%f"

#: Timing fields the trace writer zeroes under ``FixedClock`` (MOD-00 §12,
#: MOD-01/12 durability row). Names, not values: they are the register's list.
FIXED_CLOCK_ZEROED_FIELDS = frozenset({"duration_ms", "latency_ms", "duration_s", "wall_s", "sandbox_s"})

#: AUDIT-FINDINGS-2026-11-26 S-52: jittered retry delays, kill/abort halts and the
#: fire timestamp are timing fields too, and an unzeroed one breaks the
#: "run it twice, same hash" claim. Zeroed in addition to the register's list.
FIXED_CLOCK_ZEROED_TIMING_EXTRA = frozenset({"delay_ms", "halt_ms", "fire_mono_ns"})

#: Everything :func:`normalize_timing` clears when the clock is fixed.
ZEROED_TIMING_FIELDS = FIXED_CLOCK_ZEROED_FIELDS | FIXED_CLOCK_ZEROED_TIMING_EXTRA


def _instant_to_iso(moment: datetime) -> str:
    """UTC, milliseconds, literal ``Z`` -- never ``+00:00``."""
    return moment.astimezone(UTC).strftime(_STAMP)[:-3] + "Z"


def _zero_for(name: str, value: Any) -> Any:
    """The zero of ``value``'s own kind, chosen by the field's unit suffix."""
    if name.endswith(("_ms", "_ns")):
        return 0
    if name.endswith("_s"):
        return 0.0
    if isinstance(value, bool):
        return False
    if isinstance(value, float):
        return 0.0
    return 0


def normalize_timing(data: Mapping[str, Any]) -> dict[str, Any]:
    """Return a copy of ``data`` with every :data:`ZEROED_TIMING_FIELDS` entry zeroed.

    Nested objects and lists of objects are walked, because timing fields live
    inside ``*.data`` payloads. The input is never mutated.
    """
    out: dict[str, Any] = {}
    for key, value in data.items():
        if key in ZEROED_TIMING_FIELDS:
            out[key] = _zero_for(key, value)
        elif isinstance(value, Mapping):
            out[key] = normalize_timing(value)
        elif isinstance(value, list):
            out[key] = [normalize_timing(item) if isinstance(item, Mapping) else item for item in value]
        else:
            out[key] = value
    return out


@runtime_checkable
class Clock(Protocol):
    """The injected time seam (MOD-00 §5, extended by MOD-15 in §12).

    Implementations must never touch the wall clock *behind* this interface:
    budget, deadlines and the watchdog read ``time.monotonic()`` directly.
    """

    #: True for a deterministic replay clock.
    fixed: bool

    #: True when the trace writer must clear :data:`ZEROED_TIMING_FIELDS`.
    zero_timing: bool

    def now_iso(self) -> str:
        """UTC RFC 3339 with milliseconds and a literal ``Z``."""
        ...

    def mono_ns(self) -> int:
        """Monotonic nanoseconds, paired with the most recent :meth:`now_iso`."""
        ...

    async def sleep(self, seconds: float) -> None:
        """Wait; a fixed clock advances its virtual timeline instead of blocking."""
        ...

    def normalize_timing(self, data: Mapping[str, Any]) -> dict[str, Any]:
        """Apply this clock's normalisation to an event payload."""
        ...


class SystemClock:
    """The real clock: UTC for ``ts``, ``time.monotonic_ns()`` for ``mono_ns``."""

    fixed = False
    zero_timing = False
    zeroed_fields: frozenset[str] = frozenset()

    def now_iso(self) -> str:
        return _instant_to_iso(datetime.now(UTC))

    def mono_ns(self) -> int:
        return time.monotonic_ns()

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(max(0.0, seconds))

    def normalize_timing(self, data: Mapping[str, Any]) -> dict[str, Any]:
        """A real clock keeps real timings; the payload is copied, not changed."""
        return dict(data)


class FixedClock:
    """Deterministic clock for byte-identical replay (MOD-00 §1, MOD-01 §5.11).

    ``now_iso()`` returns :data:`FIXED_EPOCH_ISO` plus the current tick, then
    advances the tick by one millisecond. ``mono_ns()`` returns the tick of the
    most recent ``now_iso()`` in nanoseconds (0 before the first one) and never
    advances the tick. See the module docstring for the worked sequence.
    """

    fixed = True
    zero_timing = True
    zeroed_fields = ZEROED_TIMING_FIELDS

    def __init__(self, start_ms: int = 0) -> None:
        if start_ms < 0:
            raise ValueError("start_ms must be >= 0")
        self._start_ms = int(start_ms)
        self._tick = 0
        self._last: int | None = None

    # ------------------------------------------------------------------ #
    # constructors / state                                                #
    # ------------------------------------------------------------------ #
    @classmethod
    def from_iso(cls, stamp: str, *, offset_ms: int = 0) -> FixedClock:
        """A clock whose first ``now_iso()`` returns ``stamp`` plus ``offset_ms``.

        ``stamp`` must be UTC RFC 3339 with milliseconds and a trailing ``Z``.
        """
        text = stamp.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        moment = datetime.fromisoformat(text)
        if moment.tzinfo is None:
            raise ValueError("timestamp must carry an offset")
        delta = moment.astimezone(UTC) - _EPOCH
        millis = delta.days * 86_400_000 + delta.seconds * 1_000 + delta.microseconds // 1_000
        return cls(millis + offset_ms)

    @property
    def seq(self) -> int:
        """The tick the next ``now_iso()`` will use (0-based, ``k`` in MOD-00 §1)."""
        return self._tick

    # ------------------------------------------------------------------ #
    # Clock protocol                                                      #
    # ------------------------------------------------------------------ #
    def now_iso(self) -> str:
        tick = self._tick
        self._tick += 1
        self._last = tick
        return _instant_to_iso(_EPOCH + timedelta(milliseconds=self._start_ms + tick))

    def mono_ns(self) -> int:
        return (self._last if self._last is not None else 0) * _NS_PER_MS

    async def sleep(self, seconds: float) -> None:
        """Advance the virtual timeline; never blocks, never touches the wall clock.

        The next ``now_iso()`` shows the elapsed virtual time. Determinism is
        preserved: the same call sequence always yields the same timestamps.
        """
        self.advance_ms(round(max(0.0, seconds) * 1_000))

    def normalize_timing(self, data: Mapping[str, Any]) -> dict[str, Any]:
        return normalize_timing(data)

    # ------------------------------------------------------------------ #
    # helpers                                                             #
    # ------------------------------------------------------------------ #
    def advance_ms(self, milliseconds: int) -> None:
        """Move the virtual timeline forward by ``milliseconds`` (no-op if <= 0)."""
        if milliseconds > 0:
            self._tick += int(milliseconds)

    def advance_to(self, stamp: str) -> None:
        """Jump the next ``now_iso()`` to ``stamp`` (never backwards)."""
        other = type(self).from_iso(stamp)
        target = other._start_ms - self._start_ms
        if target > self._tick:
            self._tick = target
