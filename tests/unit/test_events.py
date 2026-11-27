"""MOD-00 §7: the trace event envelope and the kind catalogue.

The chain rule is recomputed here from ``hashlib`` and plain ``json.dumps``, so these tests would
still fail if ``vigil.util.canon`` drifted away from the profile the contract names.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

import pytest

from vigil.events import (
    ENVELOPE_V,
    EPHEMERAL_KINDS,
    GENESIS,
    REQUIRED_DATA,
    body_of,
    check_data,
    is_ephemeral,
    link,
    make_event,
)

RUN_ID = "r_0000000000000000"
TS = "1970-01-01T00:00:00.000Z"
BODY: dict[str, Any] = {
    "v": ENVELOPE_V,
    "run_id": RUN_ID,
    "seq": 7,
    "ts": TS,
    "mono_ns": 7_000_000,
    "kind": "phase_enter",
    "phase": "ANALYZE",
    "data": {"phase": "ANALYZE", "n": 1, "why": "gather done"},
}


def _independent_link(prev: str, body: dict[str, Any]) -> str:
    payload = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(prev.encode("ascii") + payload).hexdigest()


def _event(kind: str = "phase_enter") -> Any:
    return make_event(
        run_id=RUN_ID,
        seq=0,
        ts=TS,
        mono_ns=0,
        kind=kind,
        phase="ANALYZE",
        data={"phase": "ANALYZE"},
        prev=GENESIS,
    )


# --------------------------------------------------------------------------- #
# the chain rule                                                              #
# --------------------------------------------------------------------------- #
def test_link_is_sha256_of_prev_ascii_plus_the_canonical_body() -> None:
    assert link(GENESIS, BODY) == _independent_link(GENESIS, BODY)
    assert link("ab" * 32, BODY) == _independent_link("ab" * 32, BODY)
    assert link(GENESIS, BODY) != link(GENESIS, {**BODY, "seq": 8})
    assert link(GENESIS, BODY) != link("ab" * 32, BODY)


def test_link_refuses_a_non_string_prev() -> None:
    with pytest.raises(TypeError):
        link(b"not-a-hex-string", BODY)  # type: ignore[arg-type]


def test_make_event_links_its_body() -> None:
    event = _event()
    assert event.prev == GENESIS
    assert event.hash == link(GENESIS, event.body())
    assert event.verify_hash() is True
    assert event.body() == {
        "v": ENVELOPE_V,
        "run_id": RUN_ID,
        "seq": 0,
        "ts": TS,
        "mono_ns": 0,
        "kind": "phase_enter",
        "phase": "ANALYZE",
        "data": {"phase": "ANALYZE"},
    }


def test_line_is_canonical_json_plus_a_newline() -> None:
    event = _event()
    line = event.line()
    assert line.endswith(b"\n")
    expected = (
        json.dumps(json.loads(line), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
            "utf-8"
        )
        + b"\n"
    )
    assert line == expected
    assert json.loads(line)["hash"] == event.hash


def test_make_event_refuses_ephemeral_kinds() -> None:
    for kind in ("heartbeat", "proc_tree"):
        with pytest.raises(ValueError):
            _event(kind)
    assert is_ephemeral("heartbeat") is True
    assert is_ephemeral("proc_tree") is True
    assert is_ephemeral("budget") is False


def test_tampering_with_data_breaks_verify_hash() -> None:
    event = _event()
    tampered = event.model_copy(update={"data": {"phase": "DONE"}})
    assert tampered.hash == event.hash
    assert tampered.data != event.data
    assert tampered.verify_hash() is False


def test_tampering_with_the_envelope_breaks_verify_hash() -> None:
    event = _event()
    assert event.model_copy(update={"seq": 1}).verify_hash() is False
    assert event.model_copy(update={"ts": "1970-01-01T00:00:00.001Z"}).verify_hash() is False


# --------------------------------------------------------------------------- #
# the catalogue                                                               #
# --------------------------------------------------------------------------- #
def test_check_data_names_the_missing_required_keys() -> None:
    assert check_data("tool_call", {"call_id": "c_0001"}) == ["status", "tool"]
    assert check_data("tool_call", {"call_id": "c_0001", "tool": "get_pr", "status": "ok"}) == []
    assert check_data("tool_call", {}) == ["call_id", "status", "tool"]


def test_check_data_is_silent_for_an_unknown_kind() -> None:
    assert check_data("not_a_kind", {}) == []
    assert check_data("not_a_kind", {"anything": 1}) == []


def test_body_of_matches_the_event_body() -> None:
    event = _event()
    parsed = json.loads(event.model_dump_json())
    assert body_of(parsed) == event.body()
    assert "prev" not in body_of(parsed)
    assert "hash" not in body_of(parsed)


def test_required_data_is_a_catalogue_of_frozensets_of_strings() -> None:
    for kind, required in REQUIRED_DATA.items():
        assert isinstance(kind, str) and kind, kind
        assert isinstance(required, frozenset), kind
        assert all(isinstance(key, str) and key for key in required), kind
    assert REQUIRED_DATA["tool_call"] == frozenset({"call_id", "tool", "status"})
    assert REQUIRED_DATA["run_end"] == frozenset({"status", "reasons"})
    assert REQUIRED_DATA["seal"] == frozenset({"head_hash", "n_events", "sig", "pubkey_fp"})


def test_ephemeral_kinds_are_not_in_the_catalogue() -> None:
    """A bus-only kind is never chained, so it can never have required data fields."""
    assert EPHEMERAL_KINDS.isdisjoint(REQUIRED_DATA)
    assert is_ephemeral("heartbeat") and not is_ephemeral("seal")
