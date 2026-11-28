"""Trace tailer tests (MOD-13 §5.7).

The tailer is what makes a run in ANOTHER process visible, so these tests are about the ways
following an appended file goes wrong: re-reading, publishing half a line, drawing an event twice,
and a file that gets truncated when a new run reuses the path.
"""

from __future__ import annotations

from pathlib import Path

from vigil.events import GENESIS, make_event
from vigil.monitor.bus import EventBus
from vigil.monitor.tail import TraceTailer


def _line(seq: int, run_id: str = "r_t", kind: str = "phase_enter", phase: str = "PLAN") -> bytes:
    data = {"status": "done"} if kind == "run_end" else {"phase": phase}
    return (
        make_event(
            run_id=run_id,
            seq=seq,
            ts=f"1970-01-01T00:00:{seq:02d}.000Z",
            mono_ns=seq * 1000,
            kind=kind,
            phase=phase,
            data=data,
            prev=GENESIS,
        ).model_dump_json()
        + "\n"
    ).encode()


def _write(trace: Path, blob: bytes, *, mode: str = "ab") -> None:
    with trace.open(mode) as handle:
        handle.write(blob)


def test_a_new_file_is_read_from_the_beginning(tmp_path: Path) -> None:
    """Starting at the END would skip a run that finished before the monitor looked -- the run a
    viewer most wants to see."""
    trace = tmp_path / "run.jsonl"
    _write(trace, _line(0) + _line(1) + _line(2), mode="wb")
    bus = EventBus()
    tail = TraceTailer(bus=bus, traces_dir=tmp_path)
    assert tail.poll() == 3
    assert [e.seq for e in bus.ring("r_t")] == [0, 1, 2]


def test_a_second_poll_reads_nothing_new(tmp_path: Path) -> None:
    trace = tmp_path / "run.jsonl"
    _write(trace, _line(0) + _line(1), mode="wb")
    bus = EventBus()
    tail = TraceTailer(bus=bus, traces_dir=tmp_path)
    assert tail.poll() == 2
    assert tail.poll() == 0
    assert len(bus.ring("r_t")) == 2


def test_a_partial_line_is_held_until_it_is_complete(tmp_path: Path) -> None:
    """A writer may be mid-append. Publishing half a JSON line would put a broken event on screen."""
    trace = tmp_path / "run.jsonl"
    blob = _line(0)
    _write(trace, blob[:20], mode="wb")
    bus = EventBus()
    tail = TraceTailer(bus=bus, traces_dir=tmp_path)
    assert tail.poll() == 0
    assert bus.ring("r_t") == []
    _write(trace, blob[20:])
    assert tail.poll() == 1
    assert len(bus.ring("r_t")) == 1


def test_a_duplicate_sequence_is_never_drawn_twice(tmp_path: Path) -> None:
    trace = tmp_path / "run.jsonl"
    _write(trace, _line(0) + _line(1), mode="wb")
    bus = EventBus()
    tail = TraceTailer(bus=bus, traces_dir=tmp_path)
    tail.poll()
    # rewind the offset, as if the file had been re-read
    tail._files[trace].offset = 0
    tail.poll()
    assert [e.seq for e in bus.ring("r_t")] == [0, 1]
    assert tail.stats.duplicate >= 1


def test_a_corrupt_line_is_counted_and_does_not_stop_the_tail(tmp_path: Path) -> None:
    trace = tmp_path / "run.jsonl"
    _write(trace, b"{not json}\n" + _line(1), mode="wb")
    bus = EventBus()
    tail = TraceTailer(bus=bus, traces_dir=tmp_path)
    assert tail.poll() == 1
    assert tail.stats.malformed == 1
    assert [e.seq for e in bus.ring("r_t")] == [1]


def test_truncation_restarts_and_forgets_the_old_sequences(tmp_path: Path) -> None:
    """A new run reusing the path must not have its events suppressed as duplicates."""
    trace = tmp_path / "run.jsonl"
    _write(trace, _line(0) + _line(1) + _line(2), mode="wb")
    bus = EventBus()
    tail = TraceTailer(bus=bus, traces_dir=tmp_path)
    tail.poll()
    _write(trace, _line(0, run_id="r_new"), mode="wb")
    assert tail.poll() == 1
    assert any(e.run_id == "r_new" for e in bus.ring("r_new"))


def test_the_tailer_describes_the_runs_it_reads(tmp_path: Path) -> None:
    """This is what lets `/runs` list a run the monitor process did not start."""
    trace = tmp_path / "run.jsonl"
    _write(trace, _line(0) + _line(1) + _line(2, kind="run_end", phase="DONE"), mode="wb")
    tail = TraceTailer(bus=EventBus(), traces_dir=tmp_path)
    tail.poll()
    runs = tail.runs()
    assert len(runs) == 1
    assert runs[0]["run_id"] == "r_t"
    assert runs[0]["phase"] == "DONE"
    assert runs[0]["status"] == "done"
    assert runs[0]["events"] == 3


def test_a_missing_directory_is_not_an_error(tmp_path: Path) -> None:
    """A monitor started before any trace exists must serve, not crash."""
    tail = TraceTailer(bus=EventBus(), traces_dir=tmp_path / "nope")
    assert tail.poll() == 0
    assert tail.runs() == []


def test_several_trace_files_are_followed(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    _write(tmp_path / "a" / "run.jsonl", _line(0, run_id="r_a"), mode="wb")
    _write(tmp_path / "b" / "run.jsonl", _line(0, run_id="r_b"), mode="wb")
    bus = EventBus()
    tail = TraceTailer(bus=bus, traces_dir=tmp_path)
    assert tail.poll() == 2
    assert {e.run_id for e in bus.ring("r_a")} == {"r_a"}
    assert {e.run_id for e in bus.ring("r_b")} == {"r_b"}
    assert tail.stats.files == 2


def test_the_tailer_publishes_what_the_dashboard_would_see(tmp_path: Path) -> None:
    """A subscriber to the bus receives the tailed events, which is the whole point."""
    import asyncio

    trace = tmp_path / "run.jsonl"
    _write(trace, _line(0) + _line(1) + _line(2), mode="wb")
    bus = EventBus()
    tail = TraceTailer(bus=bus, traces_dir=tmp_path)

    async def drain() -> list[int]:
        sub = bus.subscribe("r_t")
        tail.poll()  # history is replayed to a late subscriber
        out = []
        for _ in range(3):
            event = await asyncio.wait_for(sub.__anext__(), timeout=2)
            out.append(event.seq)
        return out

    assert asyncio.run(drain()) == [0, 1, 2]
