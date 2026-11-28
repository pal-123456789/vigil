"""Unit tests for cassette keys, files and the store (MOD-02).

`vigil.llm.cassettes` is what makes a keyless run reproducible, and until now nothing tested it
directly -- it was only exercised by accident through `--mode replay`. The properties worth pinning
are the ones whose failure is silent:

* a key that drifts (a volatile field leaks in, or a real content change stops mattering) makes
  replay either miss for no reason or, worse, serve an answer to a question nobody asked;
* a miss that is not loud turns a free, keyless run into a paid one;
* a corrupt cassette must be reported as `CassetteCorrupt`, never as a miss and never as a crash with
  an unrelated exception type, because callers branch on the type;
* the purpose becomes a file name, so it must never be able to leave the cassette directory.

Each assertion is chosen so that the plausible regression (drop a field from `KEY_FIELDS`, widen it,
treat a bad digest as a miss, stop sanitising the file name) fails it.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from vigil.errors import CassetteCorrupt, CassetteMiss
from vigil.llm.cassettes import KEY_FIELDS, Cassette, CassetteKey, CassetteStore, key_for
from vigil.llm.gateway import LLMGateway, RouteTable
from vigil.llm.types import LLMRequest, LLMResponse, Message, ProviderCaps
from vigil.reliability.retry import RetryPolicy

BASE: dict[str, Any] = {
    "purpose": "analyze",
    "model": "m-1",
    "messages": [
        {"role": "system", "content": "You review code."},
        {"role": "user", "content": "diff --git a/x b/x"},
    ],
    "temperature": 0.0,
    "max_tokens": 1000,
    "response_format": "findings/v1",
}


def _key(**overrides: Any) -> CassetteKey:
    payload = {**BASE, **overrides}
    return key_for(payload)


def _digest(n: int, prefix: str = "") -> str:
    """A syntactically valid 64-hex digest, controllable in its leading characters."""
    return (prefix + "0" * 64)[:60] + f"{n:04x}"


# --------------------------------------------------------------------------- #
# key_for: stability
# --------------------------------------------------------------------------- #
def test_the_same_content_gives_the_same_key() -> None:
    first, second = _key(), _key()
    assert first == second
    assert len(first.digest) == 64
    assert set(first.digest) <= set("0123456789abcdef")


def test_the_key_is_the_documented_hash_of_the_payload() -> None:
    """Pin the algorithm independently of `canon`: sorted compact JSON, SHA-256.

    If the canonical profile or the field set ever changes, every bundled cassette silently stops
    matching. Re-deriving the digest here with nothing but the stdlib makes that a loud failure.
    """
    expected = hashlib.sha256(
        json.dumps(BASE, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    assert _key().digest == expected


def test_key_fields_are_exactly_the_documented_set() -> None:
    assert set(KEY_FIELDS) == {"purpose", "model", "messages", "temperature", "max_tokens", "response_format"}


def test_the_key_exposes_purpose_and_model_for_humans() -> None:
    key = _key()
    assert key.purpose == "analyze"
    assert key.model == "m-1"
    assert "analyze" in key.rendered
    assert len(key.rendered) <= 200, "the human-readable form is bounded"


def test_dict_key_order_does_not_matter() -> None:
    reordered = dict(reversed(list(BASE.items())))
    assert key_for(reordered).digest == _key().digest
    nested = {**BASE, "messages": [{"content": "You review code.", "role": "system"}, BASE["messages"][1]]}
    assert key_for(nested).digest == _key().digest


def test_an_object_and_a_dict_with_the_same_content_share_a_key() -> None:
    """The gateway passes a dict; a caller holding an object must land on the same cassette."""
    assert key_for(SimpleNamespace(**BASE)).digest == _key().digest


@pytest.mark.parametrize(
    "volatile",
    [
        {"request_id": "req_123"},
        {"timestamp": "2026-11-29T00:00:00Z"},
        {"attempt": 3},
        {"trace_id": "abc", "run_id": "r_1"},
        {"schema_id": "something-else"},
        {"cache_breakpoints": 2},
    ],
)
def test_volatile_fields_never_enter_the_key(volatile: dict[str, Any]) -> None:
    """A retry counter or a request id must not make a replay miss."""
    assert key_for({**BASE, **volatile}).digest == _key().digest
    assert key_for(SimpleNamespace(**{**BASE, **volatile})).digest == _key().digest


def test_a_none_field_is_the_same_as_an_absent_field() -> None:
    without = {k: v for k, v in BASE.items() if k != "response_format"}
    assert key_for({**BASE, "response_format": None}).digest == key_for(without).digest


# --------------------------------------------------------------------------- #
# key_for: sensitivity
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("field", "changed"),
    [
        ("purpose", "verify"),
        ("model", "m-2"),
        ("temperature", 0.7),
        ("max_tokens", 1001),
        ("response_format", "findings/v2"),
        ("messages", [BASE["messages"][0]]),
        ("messages", list(reversed(BASE["messages"]))),
        (
            "messages",
            [BASE["messages"][0], {"role": "user", "content": "diff --git a/x b/y"}],
        ),
        (
            "messages",
            [BASE["messages"][0], {"role": "assistant", "content": "diff --git a/x b/x"}],
        ),
        (
            "messages",
            [BASE["messages"][0], {"role": "user", "content": "diff --git a/x b/x "}],
        ),
    ],
)
def test_any_content_change_changes_the_key(field: str, changed: Any) -> None:
    """A prompt edit SHOULD invalidate its recording -- down to one trailing space or a role swap."""
    assert _key(**{field: changed}).digest != _key().digest


def test_an_added_optional_field_changes_the_key() -> None:
    without = {k: v for k, v in BASE.items() if k != "response_format"}
    assert key_for(without).digest != _key().digest


def test_every_key_field_participates() -> None:
    """Dropping any one field from the key would let two different requests share an answer."""
    seen = {_key().digest}
    changes = {
        "purpose": "other",
        "model": "other",
        "messages": [],
        "temperature": 0.5,
        "max_tokens": 1,
        "response_format": "other",
    }
    assert set(changes) == set(KEY_FIELDS)
    for field, value in changes.items():
        digest = _key(**{field: value}).digest
        assert digest not in seen, f"{field} does not influence the key"
        seen.add(digest)


def test_unicode_content_is_keyed_by_its_characters() -> None:
    assert (
        _key(messages=[{"role": "user", "content": "café"}]).digest
        != _key(messages=[{"role": "user", "content": "cafe"}]).digest
    )


# --------------------------------------------------------------------------- #
# Cassette: one line
# --------------------------------------------------------------------------- #
def test_a_line_round_trips() -> None:
    original = Cassette("k" * 64, {"text": "hello", "tokens_in": 3, "model": "m"})
    raw = original.line()
    assert raw.endswith(b"\n")
    assert raw.count(b"\n") == 1, "one cassette is exactly one line"
    parsed = Cassette.parse(raw)
    assert parsed.key == original.key
    assert parsed.response == original.response
    assert parsed.digest == original.digest


def test_the_line_carries_its_own_digest() -> None:
    body = json.loads(Cassette("k", {"text": "x"}).line())
    assert set(body) == {"k", "r", "d"}
    assert len(body["d"]) == 64


def test_a_tampered_response_is_corruption_not_a_hit() -> None:
    body = json.loads(Cassette("k" * 64, {"text": "the real answer"}).line())
    body["r"]["text"] = "an answer somebody edited"
    with pytest.raises(CassetteCorrupt):
        Cassette.parse(json.dumps(body).encode())


def test_a_tampered_key_is_corruption() -> None:
    body = json.loads(Cassette("a" * 64, {"text": "x"}).line())
    body["k"] = "b" * 64
    with pytest.raises(CassetteCorrupt):
        Cassette.parse(json.dumps(body).encode())


def test_a_truncated_line_is_corruption() -> None:
    raw = Cassette("k" * 64, {"text": "x" * 200}).line()
    with pytest.raises(CassetteCorrupt):
        Cassette.parse(raw[: len(raw) // 2])


def test_non_json_is_corruption() -> None:
    with pytest.raises(CassetteCorrupt):
        Cassette.parse(b"this is not json\n")


def test_a_line_cut_inside_a_multibyte_character_is_corruption() -> None:
    """Responses are written with ensure_ascii=False, so non-ASCII text is raw UTF-8 on disk and a
    truncated file can end mid-character. That must surface as `CassetteCorrupt`, the type callers
    branch on, and not as a stray `UnicodeDecodeError`."""
    raw = Cassette("k" * 64, {"text": "résumé ☃"}).line()
    cut = raw.index("☃".encode()) + 1  # one byte into a three-byte character
    with pytest.raises(CassetteCorrupt):
        Cassette.parse(raw[:cut])


@pytest.mark.parametrize("raw", [b"[1, 2, 3]", b"null", b'"a string"', b"42"])
def test_valid_json_that_is_not_an_object_is_corruption(raw: bytes) -> None:
    """A damaged file can still be valid JSON. It must not escape as an AttributeError."""
    with pytest.raises(CassetteCorrupt):
        Cassette.parse(raw)


@pytest.mark.parametrize("response", ["[1, 2]", '"just text"', "7", "null"])
def test_a_response_that_is_not_an_object_is_corruption(response: str) -> None:
    """The gateway reads the response with `.get`; a list or string would crash it far from the cause."""
    with pytest.raises(CassetteCorrupt):
        Cassette.parse(f'{{"k":"{"a" * 64}","r":{response}}}'.encode())


# --------------------------------------------------------------------------- #
# CassetteStore: record and replay
# --------------------------------------------------------------------------- #
def test_record_then_replay_round_trip(tmp_path: Path) -> None:
    key = _key()
    response = {"text": "recorded", "model": "m-1", "tokens_in": 10, "tokens_out": 4, "stop_reason": "stop"}
    CassetteStore(tmp_path, mode="record").record(key, response)

    replay = CassetteStore(tmp_path, mode="replay")  # a fresh store: nothing is cached in memory
    assert replay.lookup(key) == response
    assert replay.stats == {"hits": 1, "misses": 0, "recorded": 0}


def test_record_writes_one_file_per_purpose(tmp_path: Path) -> None:
    store = CassetteStore(tmp_path, mode="record")
    store.record(_key(purpose="analyze"), {"text": "a"})
    store.record(_key(purpose="verify"), {"text": "v"})
    assert sorted(p.name for p in tmp_path.iterdir()) == ["analyze.jsonl", "verify.jsonl"]
    assert store.stats["recorded"] == 2


def test_record_appends_and_never_truncates(tmp_path: Path) -> None:
    store = CassetteStore(tmp_path, mode="record")
    first, second = _key(model="a"), _key(model="b")
    store.record(first, {"text": "one"})
    store.record(second, {"text": "two"})
    assert len((tmp_path / "analyze.jsonl").read_bytes().splitlines()) == 2
    replay = CassetteStore(tmp_path)
    assert replay.lookup(first)["text"] == "one"
    assert replay.lookup(second)["text"] == "two"


def test_record_creates_missing_directories(tmp_path: Path) -> None:
    deep = tmp_path / "a" / "b" / "cassettes"
    CassetteStore(deep, mode="record").record(_key(), {"text": "x"})
    assert (deep / "analyze.jsonl").is_file()


def test_the_last_recording_of_a_key_wins(tmp_path: Path) -> None:
    """Re-recording after a prompt fix appends; replay must serve the newest answer."""
    store = CassetteStore(tmp_path, mode="record")
    store.record(_key(), {"text": "stale"})
    store.record(_key(), {"text": "fresh"})
    assert CassetteStore(tmp_path).lookup(_key())["text"] == "fresh"


def test_non_ascii_responses_survive_the_round_trip(tmp_path: Path) -> None:
    response = {"text": "résumé ☃ 日本語 \U0001f50d"}
    CassetteStore(tmp_path, mode="record").record(_key(), response)
    assert CassetteStore(tmp_path).lookup(_key()) == response


def test_a_response_that_cannot_be_serialised_writes_nothing(tmp_path: Path) -> None:
    store = CassetteStore(tmp_path, mode="record")
    with pytest.raises(ValueError, match="bytes"):
        store.record(_key(), {"text": b"raw bytes are not canonicalisable"})
    assert not list(tmp_path.glob("*.jsonl")), "no half-written file may be left behind"
    assert store.stats["recorded"] == 0


def test_replay_finds_a_recording_in_any_file_of_the_directory(tmp_path: Path) -> None:
    CassetteStore(tmp_path, mode="record").record(_key(purpose="verify"), {"text": "v"})
    assert CassetteStore(tmp_path).lookup(_key(purpose="verify"))["text"] == "v"


def test_blank_lines_in_a_cassette_file_are_ignored(tmp_path: Path) -> None:
    path = tmp_path / "analyze.jsonl"
    cassette = Cassette(_key().digest, {"text": "x"})
    path.write_bytes(b"\n" + cassette.line() + b"   \n\n")
    assert CassetteStore(tmp_path).lookup(_key()) == {"text": "x"}


def test_the_bundled_corpus_loads_and_every_line_verifies() -> None:
    """The cassettes committed with the project are what a judge replays; a corrupt one breaks every
    `--mode replay` run. `_load` raises on a bad digest, so loading it is the verification."""
    bundled = Path(__file__).resolve().parents[1] / "cassettes"
    index = CassetteStore(bundled)._load()
    assert index, "the bundled corpus must not be empty"
    assert all(len(k) == 64 for k in index)


# --------------------------------------------------------------------------- #
# CassetteStore: a miss is loud
# --------------------------------------------------------------------------- #
def test_a_miss_raises_and_names_the_key(tmp_path: Path) -> None:
    CassetteStore(tmp_path, mode="record").record(_key(), {"text": "x"})
    other = _key(messages=[{"role": "user", "content": "a different prompt"}])
    store = CassetteStore(tmp_path)
    with pytest.raises(CassetteMiss) as caught:
        store.lookup(other)
    assert caught.value.key == other.digest
    assert caught.value.reason == "miss"
    assert other.digest in str(caught.value)
    assert store.stats == {"hits": 0, "misses": 1, "recorded": 0}


def test_a_miss_does_not_return_a_neighbouring_answer(tmp_path: Path) -> None:
    """A near-identical prompt must raise, not quietly reuse the closest recording."""
    CassetteStore(tmp_path, mode="record").record(_key(), {"text": "answer to the OTHER question"})
    with pytest.raises(CassetteMiss):
        CassetteStore(tmp_path).lookup(_key(max_tokens=1001))


def test_a_miss_against_a_directory_that_does_not_exist_is_a_miss(tmp_path: Path) -> None:
    missing = tmp_path / "never-created"
    store = CassetteStore(missing)
    with pytest.raises(CassetteMiss) as caught:
        store.lookup(_key())
    assert caught.value.nearest is None
    assert not missing.exists(), "a replay must have no side effects on disk"


def test_a_replay_lookup_never_writes(tmp_path: Path) -> None:
    CassetteStore(tmp_path, mode="record").record(_key(), {"text": "x"})
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    store = CassetteStore(tmp_path)
    store.lookup(_key())
    with pytest.raises(CassetteMiss):
        store.lookup(_key(model="nope"))
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before


def test_the_miss_names_the_nearest_key_by_shared_prefix(tmp_path: Path) -> None:
    near = Cassette("abcd" + "1" * 60, {"text": "near"})
    far = Cassette("ffff" + "2" * 60, {"text": "far"})
    (tmp_path / "analyze.jsonl").write_bytes(far.line() + near.line())
    wanted = CassetteKey(purpose="analyze", model="m", rendered="", digest="abcd" + "9" * 60)
    with pytest.raises(CassetteMiss) as caught:
        CassetteStore(tmp_path).lookup(wanted)
    assert caught.value.nearest == near.key


def test_no_nearest_is_named_when_nothing_is_close(tmp_path: Path) -> None:
    """Fewer than four shared characters is noise; pointing at it would mislead more than help."""
    only = Cassette("abc" + "1" * 61, {"text": "x"})
    (tmp_path / "analyze.jsonl").write_bytes(only.line())
    wanted = CassetteKey(purpose="analyze", model="m", rendered="", digest="abc" + "9" * 61)
    with pytest.raises(CassetteMiss) as caught:
        CassetteStore(tmp_path).lookup(wanted)
    assert caught.value.nearest is None


def test_nearest_picks_the_longest_shared_prefix(tmp_path: Path) -> None:
    short = Cassette("abcd" + "1" * 60, {"text": "short"})
    longer = Cassette("abcdef" + "1" * 58, {"text": "longer"})
    (tmp_path / "analyze.jsonl").write_bytes(short.line() + longer.line())
    wanted = CassetteKey(purpose="analyze", model="m", rendered="", digest="abcdef" + "9" * 58)
    with pytest.raises(CassetteMiss) as caught:
        CassetteStore(tmp_path).lookup(wanted)
    assert caught.value.nearest == longer.key


# --------------------------------------------------------------------------- #
# CassetteStore: corruption
# --------------------------------------------------------------------------- #
def test_a_corrupt_file_is_corruption_not_a_miss(tmp_path: Path) -> None:
    """Treating a damaged file as 'no recording' would hide it behind a replay miss."""
    good = Cassette(_key().digest, {"text": "x"}).line()
    (tmp_path / "analyze.jsonl").write_bytes(good[: len(good) // 2])
    with pytest.raises(CassetteCorrupt):
        CassetteStore(tmp_path).lookup(_key())


def test_corruption_in_one_file_is_not_hidden_by_a_hit_in_another(tmp_path: Path) -> None:
    CassetteStore(tmp_path, mode="record").record(_key(purpose="verify"), {"text": "v"})
    (tmp_path / "analyze.jsonl").write_bytes(b"{not json\n")
    with pytest.raises(CassetteCorrupt):
        CassetteStore(tmp_path).lookup(_key(purpose="verify"))


def test_a_tampered_digest_in_a_file_is_corruption(tmp_path: Path) -> None:
    body = json.loads(Cassette(_key().digest, {"text": "x"}).line())
    body["r"]["text"] = "edited by hand"
    (tmp_path / "analyze.jsonl").write_text(json.dumps(body) + "\n", encoding="utf-8")
    with pytest.raises(CassetteCorrupt):
        CassetteStore(tmp_path).lookup(_key())


def test_a_file_cut_inside_a_multibyte_character_is_corruption(tmp_path: Path) -> None:
    raw = Cassette(_key().digest, {"text": "snowman ☃"}).line()
    (tmp_path / "analyze.jsonl").write_bytes(raw[: raw.index("☃".encode()) + 1])
    with pytest.raises(CassetteCorrupt):
        CassetteStore(tmp_path).lookup(_key())


def test_the_corruption_error_names_the_file_and_line(tmp_path: Path) -> None:
    """'A corrupt line is identified rather than trusted': an operator holding a directory of
    cassettes has to be told WHICH file to repair, not just that one is damaged."""
    good = Cassette(_key().digest, {"text": "x"}).line()
    (tmp_path / "analyze.jsonl").write_bytes(good + b"{truncated\n")
    with pytest.raises(CassetteCorrupt) as caught:
        CassetteStore(tmp_path).lookup(_key())
    assert "analyze.jsonl" in str(caught.value)
    assert ":2" in str(caught.value), "the line number is part of the identification"


# --------------------------------------------------------------------------- #
# CassetteStore: the purpose becomes a file name
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "purpose",
    [
        "../../etc/passwd",
        "..\\..\\windows\\system32",
        "/absolute/path",
        "a/b/c",
        "..",
        ".",
        "with space",
        "nul\x00byte",
        "semi;colon|pipe",
    ],
)
def test_a_hostile_purpose_cannot_leave_the_directory(tmp_path: Path, purpose: str) -> None:
    root = tmp_path / "cassettes"
    store = CassetteStore(root, mode="record")
    path = store.path_for(purpose)
    assert path.parent == root
    assert path.suffix == ".jsonl"
    assert all(ch.isalnum() or ch in "-_." for ch in path.name)
    store.record(CassetteKey(purpose=purpose, model="m", rendered="", digest=_digest(1)), {"text": "x"})
    written = [p for p in tmp_path.rglob("*") if p.is_file()]
    assert written == [path]


def test_an_empty_purpose_gets_a_stable_name(tmp_path: Path) -> None:
    assert CassetteStore(tmp_path).path_for("") == tmp_path / "unknown.jsonl"


def test_ordinary_purposes_keep_their_names(tmp_path: Path) -> None:
    store = CassetteStore(tmp_path)
    assert store.path_for("analyze") == tmp_path / "analyze.jsonl"
    assert store.path_for("verify-claim_2") == tmp_path / "verify-claim_2.jsonl"


# --------------------------------------------------------------------------- #
# through the gateway: the "never a hidden live call" promise, end to end
# --------------------------------------------------------------------------- #
class _CountingProvider:
    """A provider that records how many times it was reached."""

    name = "counting"
    caps = ProviderCaps(name="counting", metered=False, max_output_tokens=8000)

    def __init__(self) -> None:
        self.calls = 0

    async def complete(self, req: object, *, cancel: object = None) -> LLMResponse:
        self.calls += 1
        return LLMResponse(
            text="live answer", model="m", provider="live", tokens_in=7, tokens_out=3, stop_reason="stop"
        )


def _gateway(provider: _CountingProvider, store: CassetteStore, *, recording: bool = False) -> LLMGateway:
    if recording:
        store.recording = True  # type: ignore[attr-defined]
    return LLMGateway(
        provider=provider,
        caps=provider.caps,
        routes=RouteTable(),
        cassette=store,
        retry_policy=RetryPolicy(attempts=1, base_delay_s=0.0001, max_delay_s=0.0002),
    )


def _request() -> LLMRequest:
    return LLMRequest(
        purpose="analyze",
        model="m",
        messages=[Message(role="user", content="please review")],
    )


def test_a_replay_miss_through_the_gateway_never_reaches_the_provider(tmp_path: Path) -> None:
    provider = _CountingProvider()
    gateway = _gateway(provider, CassetteStore(tmp_path, mode="replay"))
    with pytest.raises(CassetteMiss):
        asyncio.run(gateway.call(_request()))
    assert provider.calls == 0, "a replay miss must be loud, never a hidden live call"
    assert not list(tmp_path.glob("*.jsonl"))


def test_record_then_replay_through_the_gateway(tmp_path: Path) -> None:
    live = _CountingProvider()
    recorded = asyncio.run(
        _gateway(live, CassetteStore(tmp_path, mode="record"), recording=True).call(_request())
    )
    assert live.calls == 1
    assert recorded.text == "live answer"

    offline = _CountingProvider()
    replayed = asyncio.run(_gateway(offline, CassetteStore(tmp_path, mode="replay")).call(_request()))
    assert offline.calls == 0, "a recorded answer must be served without touching the provider"
    assert replayed.provider == "cassette"
    assert replayed.text == "live answer"
    assert (replayed.tokens_in, replayed.tokens_out) == (7, 3)
    assert replayed.cost_usd == 0.0, "a replay is free"


def test_a_changed_prompt_misses_through_the_gateway(tmp_path: Path) -> None:
    live = _CountingProvider()
    asyncio.run(_gateway(live, CassetteStore(tmp_path, mode="record"), recording=True).call(_request()))
    edited = LLMRequest(
        purpose="analyze", model="m", messages=[Message(role="user", content="please review!")]
    )
    offline = _CountingProvider()
    with pytest.raises(CassetteMiss):
        asyncio.run(_gateway(offline, CassetteStore(tmp_path, mode="replay")).call(edited))
    assert offline.calls == 0
