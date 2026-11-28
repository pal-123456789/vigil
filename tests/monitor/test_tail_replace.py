"""Regression tests for a replacement trace file.

A trace path is reused: the run id is deterministic, so `--resume` and a plain re-run write the same
file. Two adversarial passes found four ways the tailer got that wrong, and each is pinned here:

* a same-run REWRITE republished every event, so a viewer saw the run twice;
* the same-run rewrite is the case the "forget" logic exists for, and it forgot the WRONG run;
* a truncate-to-zero window made `_forget_for` return early -- it re-read the file to learn the run
  id, and an empty file has nothing to read -- so the refill was suppressed as duplicates;
* a replacement file of EXACTLY the same size was invisible, because the offset landed on a line
  boundary and size alone cannot tell "replaced" from "appended".
"""

from __future__ import annotations

import json
from pathlib import Path

from vigil.events import GENESIS, make_event
from vigil.monitor.bus import EventBus
from vigil.monitor.tail import TraceTailer


def _line(seq: int, run_id: str) -> bytes:
    return (
        make_event(
            run_id=run_id,
            seq=seq,
            ts=f"1970-01-01T00:00:{seq:02d}.000Z",
            mono_ns=seq,
            kind="phase_enter",
            phase="PLAN",
            data={"phase": "PLAN"},
            prev=GENESIS,
        ).model_dump_json()
        + "\n"
    ).encode()


def _write(path: Path, run_id: str, count: int) -> None:
    with path.open("wb") as handle:
        for seq in range(count):
            handle.write(_line(seq, run_id))


def _seqs(bus: EventBus, run_id: str) -> list[int]:
    return [e.seq for e in bus.ring(run_id)]


def test_a_new_run_reusing_the_path_is_shown(tmp_path: Path) -> None:
    """The case the forget logic exists for: a different run takes over the file name."""
    trace = tmp_path / "run.jsonl"
    bus = EventBus()
    tail = TraceTailer(bus=bus, traces_dir=tmp_path)
    _write(trace, "r_old", 3)
    assert tail.poll() == 3
    _write(trace, "r_new", 3)
    assert tail.poll() == 3
    assert _seqs(bus, "r_new") == [0, 1, 2]


def test_a_same_run_rewrite_is_not_drawn_twice(tmp_path: Path) -> None:
    """The regression: forgetting the run's sequences republished events the viewer had seen."""
    trace = tmp_path / "run.jsonl"
    bus = EventBus()
    tail = TraceTailer(bus=bus, traces_dir=tmp_path)
    _write(trace, "r_t", 4)
    tail.poll()
    _write(trace, "r_t", 4)  # same run, same sequences
    assert tail.poll() == 0
    assert _seqs(bus, "r_t") == [0, 1, 2, 3]


def test_the_run_is_remembered_across_an_empty_window(tmp_path: Path) -> None:
    """The regression: `_forget_for` re-read the file to learn the run id, and an empty file has
    nothing to read, so the refill was suppressed as duplicates."""
    trace = tmp_path / "run.jsonl"
    bus = EventBus()
    tail = TraceTailer(bus=bus, traces_dir=tmp_path)
    _write(trace, "r_t", 3)
    tail.poll()
    trace.write_bytes(b"")  # a truncation window the tailer polls inside
    tail.poll()
    _write(trace, "r_t", 3)
    tail.poll()
    assert _seqs(bus, "r_t") == [0, 1, 2]


def test_a_new_run_after_an_empty_window_is_shown(tmp_path: Path) -> None:
    trace = tmp_path / "run.jsonl"
    bus = EventBus()
    tail = TraceTailer(bus=bus, traces_dir=tmp_path)
    _write(trace, "r_old", 3)
    tail.poll()
    trace.write_bytes(b"")
    tail.poll()
    _write(trace, "r_new", 3)
    assert tail.poll() == 3
    assert _seqs(bus, "r_new") == [0, 1, 2]


def test_a_replacement_of_the_same_size_is_detected(tmp_path: Path) -> None:
    """The regression: the offset lands on a line boundary, so size alone said "no new bytes" and a
    new run whose file was exactly as long was never shown."""
    trace = tmp_path / "run.jsonl"
    bus = EventBus()
    tail = TraceTailer(bus=bus, traces_dir=tmp_path)
    _write(trace, "r_old", 3)
    first = trace.stat().st_size
    tail.poll()
    _write(trace, "r_new", 3)
    assert trace.stat().st_size == first, "the replacement must be the same length for this test"
    assert tail.poll() == 3
    assert _seqs(bus, "r_new") == [0, 1, 2]


def test_a_torn_tail_repaired_in_place_loses_nothing(tmp_path: Path) -> None:
    """The original defect: a repair truncates the damaged bytes, so the file is LARGER than the stale
    offset and `size < offset` never fired. The offset then sat mid-event."""
    trace = tmp_path / "run.jsonl"
    _write(trace, "r_t", 5)
    with trace.open("ab") as handle:
        handle.write(_line(5, "r_t")[:90])  # a torn tail
    bus = EventBus()
    tail = TraceTailer(bus=bus, traces_dir=tmp_path)
    assert tail.poll() == 5
    raw = trace.read_bytes()
    with trace.open("wb") as handle:  # the writer repairs the tail
        handle.write(raw[: raw.rfind(b"\n") + 1])
    with trace.open("ab") as handle:  # and appends
        handle.write(_line(5, "r_t"))
        handle.write(_line(6, "r_t"))
    tail.poll()
    assert _seqs(bus, "r_t") == [0, 1, 2, 3, 4, 5, 6]


def test_the_run_id_helper_tolerates_an_empty_or_torn_file(tmp_path: Path) -> None:
    empty = tmp_path / "empty.jsonl"
    empty.write_bytes(b"")
    assert TraceTailer._run_id_of(empty) == ""
    torn = tmp_path / "torn.jsonl"
    torn.write_bytes(b'{"torn":')
    assert TraceTailer._run_id_of(torn) == ""
    good = tmp_path / "good.jsonl"
    good.write_bytes(_line(0, "r_x"))
    assert TraceTailer._run_id_of(good) == "r_x"
    # and the id really is in the line, so the helper is not passing by accident
    assert json.loads(good.read_bytes())["run_id"] == "r_x"
