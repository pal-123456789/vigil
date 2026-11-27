"""Unit tests for :mod:`vigil.clock`.

Contracts under test: MOD-00 §1 (timestamp format, fixed-clock sequence),
MOD-00 §5 (the ``Clock`` protocol), MOD-00 §12's MOD-15 ``Clock.sleep`` row and
the MOD-01/12 durability row (which timing fields a fixed clock zeroes).
"""

from __future__ import annotations

import itertools
import re
import time
from datetime import UTC, datetime, timedelta

from vigil.clock import (
    FIXED_CLOCK_ZEROED_FIELDS,
    FIXED_CLOCK_ZEROED_TIMING_EXTRA,
    FIXED_EPOCH_ISO,
    ZEROED_TIMING_FIELDS,
    Clock,
    FixedClock,
    SystemClock,
)

STAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")


# --------------------------------------------------------------------------- #
# SystemClock                                                                 #
# --------------------------------------------------------------------------- #
def test_clock_01_system_now_iso_is_utc_rfc3339_with_milliseconds() -> None:
    stamp = SystemClock().now_iso()
    assert STAMP_RE.match(stamp) is not None, stamp
    assert stamp.endswith("Z")
    moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    assert moment.utcoffset() == timedelta(0)
    assert abs((datetime.now(UTC) - moment).total_seconds()) < 5.0


def test_clock_02_system_mono_ns_is_monotonic_and_real() -> None:
    clock = SystemClock()
    first = clock.mono_ns()
    second = clock.mono_ns()
    assert isinstance(first, int)
    assert second >= first
    assert abs(second - time.monotonic_ns()) < 1_000_000_000


async def test_clock_03_system_sleep_actually_waits() -> None:
    started = time.monotonic()
    await SystemClock().sleep(0.02)
    assert time.monotonic() - started >= 0.01


def test_clock_04_system_clock_declares_itself_not_fixed() -> None:
    clock = SystemClock()
    assert clock.fixed is False
    assert clock.zero_timing is False
    assert isinstance(clock, Clock)


# --------------------------------------------------------------------------- #
# FixedClock: the replay contract                                             #
# --------------------------------------------------------------------------- #
def test_clock_05_fixed_now_iso_sequence_is_epoch_plus_seq_ms() -> None:
    clock = FixedClock()
    assert FIXED_EPOCH_ISO == "1970-01-01T00:00:00.000Z"
    assert [clock.now_iso() for _ in range(3)] == [
        "1970-01-01T00:00:00.000Z",
        "1970-01-01T00:00:00.001Z",
        "1970-01-01T00:00:00.002Z",
    ]


def test_clock_06_fixed_mono_ns_is_deterministic_and_increases() -> None:
    clock = FixedClock()
    assert clock.mono_ns() == 0
    stamps: list[str] = []
    nanos: list[int] = []
    for _ in range(3):
        stamps.append(clock.now_iso())
        nanos.append(clock.mono_ns())
    assert stamps == [
        "1970-01-01T00:00:00.000Z",
        "1970-01-01T00:00:00.001Z",
        "1970-01-01T00:00:00.002Z",
    ]
    assert nanos == [0, 1_000_000, 2_000_000]
    assert all(later > earlier for earlier, later in itertools.pairwise(nanos))
    # mono_ns never advances the counter: the same tick reads the same value.
    assert clock.mono_ns() == clock.mono_ns() == 2_000_000


def test_clock_07_two_fixed_clocks_replay_identically() -> None:
    left = FixedClock()
    right = FixedClock()
    left_trace: list[tuple[str, int]] = []
    right_trace: list[tuple[str, int]] = []
    for _ in range(50):
        left_trace.append((left.now_iso(), left.mono_ns()))
        right_trace.append((right.now_iso(), right.mono_ns()))
    assert left_trace == right_trace
    assert len({stamp for stamp, _ in left_trace}) == 50
    assert [nanos for _, nanos in left_trace] == [index * 1_000_000 for index in range(50)]


def test_clock_08_fixed_seq_property_tracks_consumed_ticks() -> None:
    clock = FixedClock()
    assert clock.seq == 0
    clock.now_iso()
    assert clock.seq == 1
    clock.mono_ns()
    assert clock.seq == 1


async def test_clock_09_fixed_sleep_advances_virtually_without_waiting() -> None:
    clock = FixedClock()
    assert clock.now_iso() == "1970-01-01T00:00:00.000Z"
    started = time.monotonic()
    await clock.sleep(1.5)
    assert time.monotonic() - started < 0.5
    assert clock.now_iso() == "1970-01-01T00:00:01.501Z"
    await clock.sleep(0.0)
    assert clock.now_iso() == "1970-01-01T00:00:01.502Z"


def test_clock_10_fixed_from_iso_round_trips() -> None:
    clock = FixedClock.from_iso("2026-11-28T03:14:15.926Z")
    assert clock.now_iso() == "2026-11-28T03:14:15.926Z"
    assert clock.now_iso() == "2026-11-28T03:14:15.927Z"


def test_clock_11_fixed_start_ms_shifts_the_whole_timeline() -> None:
    clock = FixedClock(start_ms=1_000)
    assert clock.now_iso() == "1970-01-01T00:00:01.000Z"
    assert clock.mono_ns() == 0
    clock.advance_ms(500)
    assert clock.now_iso() == "1970-01-01T00:00:01.501Z"


# --------------------------------------------------------------------------- #
# FixedClock: normalisation for byte-identical traces                         #
# --------------------------------------------------------------------------- #
def test_clock_12_zeroed_field_names_are_the_registered_set() -> None:
    assert FIXED_CLOCK_ZEROED_FIELDS == frozenset(
        {"duration_ms", "latency_ms", "duration_s", "wall_s", "sandbox_s"}
    )
    assert FIXED_CLOCK_ZEROED_TIMING_EXTRA == frozenset({"delay_ms", "halt_ms", "fire_mono_ns"})
    assert ZEROED_TIMING_FIELDS == FIXED_CLOCK_ZEROED_FIELDS | FIXED_CLOCK_ZEROED_TIMING_EXTRA


def test_clock_13_fixed_clock_zeroes_timing_fields_without_mutating_input() -> None:
    payload = {
        "duration_ms": 1_234,
        "latency_ms": 12,
        "duration_s": 1.5,
        "wall_s": 4.0,
        "sandbox_s": 2.0,
        "delay_ms": 500,
        "cost_usd": 0.041237,
        "status": "ok",
        "nested": {"duration_ms": 9, "keep": 1},
        "calls": [{"latency_ms": 7, "call_id": "c_0001"}],
    }
    clock = FixedClock()
    normalized = clock.normalize_timing(payload)
    assert payload["duration_ms"] == 1_234  # input untouched
    assert normalized["duration_ms"] == 0
    assert normalized["latency_ms"] == 0
    assert normalized["duration_s"] == 0.0
    assert normalized["wall_s"] == 0.0
    assert normalized["sandbox_s"] == 0.0
    assert normalized["delay_ms"] == 0
    assert normalized["cost_usd"] == 0.041237
    assert normalized["status"] == "ok"
    assert normalized["nested"] == {"duration_ms": 0, "keep": 1}
    assert normalized["calls"] == [{"latency_ms": 0, "call_id": "c_0001"}]


def test_clock_14_system_clock_keeps_timings() -> None:
    payload = {"duration_ms": 1_234, "wall_s": 4.0}
    assert SystemClock().normalize_timing(payload) == payload
    assert FixedClock().zeroed_fields == ZEROED_TIMING_FIELDS
    assert SystemClock().zeroed_fields == frozenset()
