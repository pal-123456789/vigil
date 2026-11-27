"""MOD-12: the hash-chained trace writer, the verifier and the Ed25519 seal.

The writer is driven with a ``FixedClock``, so every timestamp is the virtual one and nothing here
touches the wall clock. Files live under ``tmp_path``; no test reads or writes a real trace.
"""

from __future__ import annotations

import itertools
import json
from pathlib import Path
from typing import Any, get_args

import pytest

from vigil.clock import FixedClock
from vigil.errors import InvariantViolation
from vigil.events import GENESIS, is_ephemeral
from vigil.models import Phase
from vigil.security.seal import SoftwareSigner, verify_seal
from vigil.trace.writer import SealedError, TraceWriter, verify_chain, verify_file

RUN_ID = "r_0000000000000000"
PHASE_VALUES = get_args(Phase)


def _writer(path: Path, **kw: Any) -> TraceWriter:
    return TraceWriter(path, run_id=RUN_ID, clock=FixedClock(0), **kw)


def _fill(writer: TraceWriter, n: int = 3, phase: str = "ANALYZE") -> list[Any]:
    return [writer.record("phase_enter", phase, {"phase": phase, "i": i}) for i in range(n)]


def _lines(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_bytes().split(b"\n") if line]


# --------------------------------------------------------------------------- #
# the chain                                                                   #
# --------------------------------------------------------------------------- #
def test_record_is_gapless_from_zero_and_links_every_line(tmp_path: Path) -> None:
    path = tmp_path / "trace.jsonl"
    writer = _writer(path)
    events = _fill(writer, 3)
    writer.close()

    assert [e.seq for e in events] == [0, 1, 2]
    assert events[0].prev == GENESIS
    for previous, event in itertools.pairwise(events):
        assert event.prev == previous.hash
    assert all(e.verify_hash() for e in events)

    verdict = verify_file(path)
    assert verdict["ok"] is True, verdict["reason"]
    assert verdict["n"] == 3
    assert verdict["head_hash"] == events[-1].hash
    assert verdict["first_bad_seq"] is None


def test_an_edited_line_is_detected(tmp_path: Path) -> None:
    path = tmp_path / "trace.jsonl"
    writer = _writer(path)
    _fill(writer, 3)
    writer.close()

    raw = path.read_bytes().rstrip(b"\n").split(b"\n")
    tampered = json.loads(raw[1])
    tampered["data"]["i"] = 999
    raw[1] = json.dumps(tampered, sort_keys=True, separators=(",", ":")).encode()
    path.write_bytes(b"\n".join(raw) + b"\n")

    verdict = verify_file(path)
    assert verdict["ok"] is False
    assert verdict["first_bad_seq"] == 1
    assert "hash mismatch" in verdict["reason"]


def test_a_deleted_line_is_detected(tmp_path: Path) -> None:
    path = tmp_path / "trace.jsonl"
    writer = _writer(path)
    _fill(writer, 3)
    writer.close()

    raw = path.read_bytes().rstrip(b"\n").split(b"\n")
    del raw[1]
    path.write_bytes(b"\n".join(raw) + b"\n")

    verdict = verify_file(path)
    assert verdict["ok"] is False
    assert verdict["first_bad_seq"] == 2
    assert "prev does not match" in verdict["reason"]


def test_verify_chain_agrees_with_verify_file_and_rejects_reordering(tmp_path: Path) -> None:
    path = tmp_path / "trace.jsonl"
    writer = _writer(path)
    _fill(writer, 3)
    writer.close()

    events = _lines(path)
    from_file = verify_file(path)
    from_memory = verify_chain(events)

    assert from_file["ok"] is True
    assert from_memory["ok"] is True
    assert from_memory["n"] == from_file["n"] == 3
    assert from_memory["head_hash"] == from_file["head_hash"]

    reordered = [events[0], events[2], events[1]]
    bad = verify_chain(reordered)
    assert bad["ok"] is False
    assert bad["first_bad_seq"] == 2


# --------------------------------------------------------------------------- #
# sealing                                                                     #
# --------------------------------------------------------------------------- #
def test_appending_after_seal_raises(tmp_path: Path) -> None:
    path = tmp_path / "trace.jsonl"
    writer = _writer(path)
    _fill(writer, 2)
    writer.seal("completed")
    assert writer.sealed is True

    with pytest.raises(SealedError):
        writer.record("phase_enter", "DONE", {"phase": "DONE"})
    with pytest.raises(SealedError):
        writer.seal("completed")


def test_seal_inherits_the_phase_of_the_preceding_run_end(tmp_path: Path) -> None:
    path = tmp_path / "trace.jsonl"
    writer = _writer(path)
    writer.record("phase_enter", "SUMMARIZE", {"phase": "SUMMARIZE"})
    writer.record("run_end", "ABORTED", {"status": "aborted", "reasons": []})
    writer.seal("aborted")

    seal = _lines(path)[-1]
    assert seal["kind"] == "seal"
    assert seal["phase"] == "ABORTED"


def test_the_seal_phase_is_always_a_closed_enum_member(tmp_path: Path) -> None:
    """Phase is a Literal, so a seal that never saw a run_end must still carry a real phase."""
    path = tmp_path / "trace.jsonl"
    writer = _writer(path)
    writer.record("phase_enter", "ANALYZE", {"phase": "ANALYZE"})
    writer.seal("completed")

    seal = _lines(path)[-1]
    assert seal["phase"] in PHASE_VALUES
    assert seal["phase"] != "-"


def test_an_unsigned_seal_is_still_a_seal(tmp_path: Path) -> None:
    path = tmp_path / "trace.jsonl"
    writer = _writer(path)
    events = _fill(writer, 2)
    payload = writer.seal("completed")

    assert payload["head_hash"] == events[-1].hash
    assert payload["n_events"] == 2
    assert payload["sig"] == ""
    assert payload["key_kind"] == "none"
    verdict = verify_file(path)
    assert verdict["ok"] is True
    assert verdict["sealed"] is True
    unsigned = verify_seal(payload["head_hash"], "", b"")
    assert unsigned.ok is False
    assert unsigned.reason == "unsigned seal"


def test_a_signed_seal_verifies_and_a_different_head_does_not(tmp_path: Path) -> None:
    path = tmp_path / "trace.jsonl"
    signer = SoftwareSigner("trace-test-seed")
    writer = _writer(path)
    _fill(writer, 2)
    payload = writer.seal("completed", signer=signer)

    assert payload["sig"]
    assert payload["pubkey_fp"] == signer.fingerprint
    assert payload["key_kind"] == "software"
    assert _lines(path)[-1]["data"]["sig"] == payload["sig"]

    good = verify_seal(payload["head_hash"], payload["sig"], signer.public_raw())
    assert good.ok is True
    assert bool(good) is True

    other_head = "f" * 64
    assert other_head != payload["head_hash"]
    bad = verify_seal(other_head, payload["sig"], signer.public_raw())
    assert bad.ok is False
    assert "signature invalid" in bad.reason


# --------------------------------------------------------------------------- #
# crash recovery                                                              #
# --------------------------------------------------------------------------- #
def test_ephemeral_kinds_are_refused_by_the_writer(tmp_path: Path) -> None:
    path = tmp_path / "trace.jsonl"
    assert is_ephemeral("heartbeat") is True
    assert is_ephemeral("proc_tree") is True
    assert is_ephemeral("budget") is False

    writer = _writer(path)
    with pytest.raises(InvariantViolation) as exc:
        writer.record("heartbeat", "ANALYZE", {"bpm": 60})
    assert exc.value.invariant == "trace"
    assert writer.n_events == 0
    writer.close()
    assert path.read_bytes() == b""


def test_a_torn_final_line_is_ignored_on_reopen(tmp_path: Path) -> None:
    path = tmp_path / "trace.jsonl"
    writer = _writer(path)
    _fill(writer, 3)
    head = writer.head_hash
    writer.close()

    with path.open("ab") as fh:
        fh.write(b'{"v":1,"run_id"')  # a short write: the tail has no newline

    resumed = _writer(path)
    assert resumed.seq == 2, "the torn tail must not be mistaken for a complete event"
    assert resumed.n_events == 3
    assert resumed.head_hash == head
    assert resumed.sealed is False
    resumed.close()


def test_reopening_resumes_the_same_chain(tmp_path: Path) -> None:
    """MOD-12 T-12-16.

    Regression guard: an earlier version restored _seq/_head_hash/_n but never _prev, which stayed
    GENESIS, so EVERY event appended after a reopen carried prev=GENESIS and verify_file() broke at
    the first resumed event.
    """
    path = tmp_path / "trace.jsonl"
    writer = _writer(path)
    _fill(writer, 3)
    head = writer.head_hash
    writer.close()

    resumed = _writer(path)
    event = resumed.record("phase_enter", "ACT", {"phase": "ACT"})
    resumed.close()

    assert event.seq == 3
    assert event.prev == head, "the resumed event must link to the restored head"
    verdict = verify_file(path)
    assert verdict["ok"] is True, verdict["reason"]
    assert verdict["n"] == 4


def test_reopening_cuts_the_torn_tail_so_the_trace_still_verifies(tmp_path: Path) -> None:
    """MOD-12 T-12-15 / E2.

    Regression guard: an earlier version skipped a torn tail but never truncated it, and reopened
    the file for append, so the next event was concatenated onto the partial line and the trace
    could never verify.
    """
    path = tmp_path / "trace.jsonl"
    writer = _writer(path)
    _fill(writer, 3)
    writer.close()

    torn = b'{"v":1,"run_id"'
    with path.open("ab") as fh:
        fh.write(torn)

    resumed = _writer(path)
    resumed.record("phase_enter", "ACT", {"phase": "ACT"})
    resumed.seal("completed")

    assert torn not in path.read_bytes(), "the torn tail must be cut, not left in the file"
    verdict = verify_file(path)
    assert verdict["ok"] is True, verdict["reason"]
