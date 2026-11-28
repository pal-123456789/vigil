"""Signed-trace verification: the seal binds to the chain, and the CLI actually checks the signature.

Two defects this file exists to keep fixed (found 29 Nov, pre-freeze):

1. ``verify_file`` checked the seal's signature against the seal's OWN declared ``head_hash`` and never
   compared that declaration with the chain head it actually follows. A forger could rewrite an early
   event, recompute every hash, keep the original seal fields, and still verify: the signature was
   over the old head, which the seal still declared.
2. ``vigil audit verify`` never supplied a public key, so a signed trace reported
   ``not_checked_no_pubkey`` forever and a trace signed by the wrong key looked the same as a right one.

Every test builds its own trace under ``tmp_path``; the wall clock and the real key directory are untouched.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from vigil.cli.main import app
from vigil.clock import FixedClock
from vigil.events import GENESIS, body_of, link
from vigil.security import seal as seal_mod
from vigil.security.seal import SoftwareSigner, fingerprint_of, parse_public_key, resolve_verify_key
from vigil.trace.writer import TraceWriter, verify_file
from vigil.util.canon import canon

RUN_ID = "r_0000000000000000"
runner = CliRunner()


def _signed_trace(path: Path, signer: SoftwareSigner | None, n: int = 4) -> dict[str, Any]:
    writer = TraceWriter(path, run_id=RUN_ID, clock=FixedClock(0))
    for i in range(n):
        writer.record("phase_enter", "ANALYZE", {"phase": "ANALYZE", "i": i})
    return writer.seal("completed", signer=signer)


def _lines(path: Path) -> list[dict[str, Any]]:
    return [json.loads(x) for x in path.read_bytes().split(b"\n") if x]


def _write(path: Path, events: list[dict[str, Any]]) -> None:
    path.write_bytes(b"".join(canon(e) + b"\n" for e in events))


def _forge(path: Path, *, event_index: int, key: str, value: object) -> None:
    """Alter one early event, then RECOMPUTE every hash after it (the chain has no secret).

    The seal event keeps its original ``data`` (head_hash, sig, n_events). Only its own prev/hash are
    recomputed, which is exactly what a competent forger does.
    """
    events = _lines(path)
    events[event_index]["data"][key] = value
    prev = GENESIS
    for ev in events:
        ev["prev"] = prev
        ev["hash"] = link(prev, body_of(ev))
        prev = ev["hash"]
    _write(path, events)


# --------------------------------------------------------------------------- #
# verify_file: the seal is bound to the chain                                  #
# --------------------------------------------------------------------------- #
def test_a_genuine_signed_trace_verifies_with_the_right_key(tmp_path: Path) -> None:
    signer = SoftwareSigner("sig-test-a")
    path = tmp_path / "t.jsonl"
    _signed_trace(path, signer)

    verdict = verify_file(path, pubkey=signer.public_raw())

    assert verdict["ok"] is True, verdict["reason"]
    assert verdict["signature_status"] == "valid"
    assert verdict["signature_checked"] is True


def test_a_rewritten_and_rechained_trace_is_rejected_even_though_the_old_signature_is_genuine(
    tmp_path: Path,
) -> None:
    """The forgery that used to pass: tamper, re-chain, keep the old seal fields."""
    signer = SoftwareSigner("sig-test-b")
    path = tmp_path / "t.jsonl"
    _signed_trace(path, signer)
    original_seal = _lines(path)[-1]["data"]

    _forge(path, event_index=1, key="i", value=999)

    # The forger's work is internally consistent: the chain itself is valid, the seal fields are untouched.
    assert _lines(path)[-1]["data"] == original_seal
    verdict = verify_file(path, pubkey=signer.public_raw())

    assert verdict["ok"] is False
    assert "rewritten and re-chained" in verdict["reason"]
    assert verdict["first_bad_seq"] == len(_lines(path)) - 1


def test_the_same_forgery_is_caught_without_a_public_key_too(tmp_path: Path) -> None:
    """Head binding needs no key: it holds for unsigned seals and for signed traces nobody supplied a key for."""
    for signer in (None, SoftwareSigner("sig-test-c")):
        path = tmp_path / f"t-{'signed' if signer else 'unsigned'}.jsonl"
        _signed_trace(path, signer)
        _forge(path, event_index=0, key="i", value=123)
        verdict = verify_file(path)
        assert verdict["ok"] is False, (signer, verdict)
        assert "re-chained" in verdict["reason"]


def test_a_trace_signed_by_a_different_key_fails_with_a_clear_reason(tmp_path: Path) -> None:
    path = tmp_path / "t.jsonl"
    maker = SoftwareSigner("the-real-operator")
    stranger = SoftwareSigner("someone-else")
    _signed_trace(path, maker)

    verdict = verify_file(path, pubkey=stranger.public_raw())

    assert verdict["ok"] is False
    assert verdict["signature_status"] == "wrong_key"
    assert maker.fingerprint in verdict["reason"] and stranger.fingerprint in verdict["reason"]


def test_a_corrupted_signature_fails_as_invalid_not_as_wrong_key(tmp_path: Path) -> None:
    signer = SoftwareSigner("sig-test-d")
    path = tmp_path / "t.jsonl"
    _signed_trace(path, signer)
    events = _lines(path)
    sig = events[-1]["data"]["sig"]
    events[-1]["data"]["sig"] = ("A" if sig[0] != "A" else "B") + sig[1:]
    events[-1]["hash"] = link(events[-1]["prev"], body_of(events[-1]))  # keep the chain itself valid
    _write(path, events)

    verdict = verify_file(path, pubkey=signer.public_raw())

    assert verdict["ok"] is False
    assert verdict["signature_status"] == "invalid"
    assert verdict["reason"].startswith("bad_signature")


def test_a_signed_trace_without_a_key_is_reported_not_checked_and_not_passed_off_as_verified(
    tmp_path: Path,
) -> None:
    signer = SoftwareSigner("sig-test-e")
    path = tmp_path / "t.jsonl"
    _signed_trace(path, signer)

    verdict = verify_file(path)

    assert verdict["ok"] is True  # integrity holds
    assert verdict["signature_status"] == "not_checked_no_pubkey"
    assert verdict["signature_checked"] is False


def test_an_unsigned_seal_says_it_proves_integrity_only(tmp_path: Path) -> None:
    path = tmp_path / "t.jsonl"
    _signed_trace(path, None)
    verdict = verify_file(path)
    assert verdict["ok"] is True
    assert verdict["signature_status"] == "unsigned"


def test_a_malformed_public_key_fails_closed(tmp_path: Path) -> None:
    """A key was supplied but cannot be used: the answer is 'no', never 'ok because we could not check'."""
    signer = SoftwareSigner("sig-test-f")
    path = tmp_path / "t.jsonl"
    _signed_trace(path, signer)

    verdict = verify_file(path, pubkey=b"\x00" * 7)

    assert verdict["ok"] is False
    assert verdict["signature_status"] in {"invalid", "wrong_key"} or verdict["signature_status"].startswith(
        "error:"
    )


# --------------------------------------------------------------------------- #
# key parsing and resolution                                                   #
# --------------------------------------------------------------------------- #
def test_parse_public_key_accepts_hex_base64_and_pem_and_rejects_nonsense() -> None:
    import base64

    from cryptography.hazmat.primitives import serialization

    signer = SoftwareSigner("parse-test")
    raw = signer.public_raw()
    pem = signer._pk.public_bytes(  # noqa: SLF001 - building a fixture, not poking production state
        encoding=serialization.Encoding.PEM, format=serialization.PublicFormat.SubjectPublicKeyInfo
    )

    assert parse_public_key(raw.hex()) == raw
    assert parse_public_key(raw.hex().upper() + "\n") == raw
    assert parse_public_key(base64.b64encode(raw)) == raw
    assert parse_public_key(pem) == raw
    for junk in (
        "",
        "not a key",
        "ab" * 31,
        "zz" * 32,
        b"-----BEGIN PUBLIC KEY-----\nAAAA\n-----END PUBLIC KEY-----",
    ):
        with pytest.raises(ValueError):
            parse_public_key(junk)


def test_resolve_verify_key_order_and_refusal_to_guess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b = SoftwareSigner("res-a"), SoftwareSigner("res-b")
    default = tmp_path / "verify.pub"
    default.write_text(a.public_raw().hex())
    monkeypatch.setattr(seal_mod, "VERIFY_PUB_PATH", default)
    monkeypatch.delenv(seal_mod.VERIFY_PUB_ENV, raising=False)

    assert resolve_verify_key(None)[0] == a.public_raw()  # default file
    monkeypatch.setenv(seal_mod.VERIFY_PUB_ENV, b.public_raw().hex())
    assert resolve_verify_key(None)[0] == b.public_raw()  # env beats the default file
    assert resolve_verify_key(a.public_raw().hex())[0] == a.public_raw()  # explicit beats env
    with pytest.raises(ValueError):  # a supplied-but-unreadable key must not degrade to "no key"
        resolve_verify_key("definitely-not-a-key")

    monkeypatch.delenv(seal_mod.VERIFY_PUB_ENV)
    default.unlink()
    assert resolve_verify_key(None) == (None, "none")
    assert fingerprint_of(a.public_raw()) == a.fingerprint


# --------------------------------------------------------------------------- #
# the CLI                                                                      #
# --------------------------------------------------------------------------- #
@pytest.fixture()
def no_default_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(seal_mod, "VERIFY_PUB_PATH", tmp_path / "absent.pub")
    monkeypatch.delenv(seal_mod.VERIFY_PUB_ENV, raising=False)


def test_cli_verifies_a_signed_trace_with_pubkey_and_reports_valid(
    tmp_path: Path, no_default_key: None
) -> None:
    signer = SoftwareSigner("cli-a")
    trace = tmp_path / "t.jsonl"
    _signed_trace(trace, signer)
    keyfile = tmp_path / "pub.txt"
    keyfile.write_text(signer.public_raw().hex())

    result = runner.invoke(
        app, ["audit", "verify", str(trace), "--pubkey", str(keyfile), "--require-signature"]
    )

    assert result.exit_code == 0, result.output
    assert "signature  valid" in result.output
    assert str(keyfile) in result.output


def test_cli_fails_a_trace_signed_by_the_wrong_key(tmp_path: Path, no_default_key: None) -> None:
    trace = tmp_path / "t.jsonl"
    _signed_trace(trace, SoftwareSigner("cli-maker"))
    wrong = SoftwareSigner("cli-wrong").public_raw().hex()

    result = runner.invoke(app, ["audit", "verify", str(trace), "--pubkey", wrong])

    assert result.exit_code == 1, result.output
    assert "BROKEN" in result.output and "wrong_key" in result.output


def test_cli_picks_up_the_default_key_file_without_a_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    signer = SoftwareSigner("cli-default")
    default = tmp_path / "verify.pub"
    default.write_text(signer.public_raw().hex())
    monkeypatch.setattr(seal_mod, "VERIFY_PUB_PATH", default)
    monkeypatch.delenv(seal_mod.VERIFY_PUB_ENV, raising=False)
    trace = tmp_path / "t.jsonl"
    _signed_trace(trace, signer)

    result = runner.invoke(app, ["audit", "verify", str(trace), "--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["signature_status"] == "valid"


def test_cli_require_signature_fails_an_unsigned_trace_but_plain_verify_does_not(
    tmp_path: Path, no_default_key: None
) -> None:
    trace = tmp_path / "t.jsonl"
    _signed_trace(trace, None)

    plain = runner.invoke(app, ["audit", "verify", str(trace)])
    strict = runner.invoke(app, ["audit", "verify", str(trace), "--require-signature"])

    assert plain.exit_code == 0 and "says nothing about who sealed it" in plain.output
    assert strict.exit_code == 1 and "--require-signature" in strict.output


def test_cli_refuses_an_unreadable_key_instead_of_silently_skipping_the_check(
    tmp_path: Path, no_default_key: None
) -> None:
    trace = tmp_path / "t.jsonl"
    _signed_trace(trace, SoftwareSigner("cli-b"))

    result = runner.invoke(app, ["audit", "verify", str(trace), "--pubkey", "garbage"])

    assert result.exit_code == 2
    assert "cannot use the public key" in result.output


def test_cli_catches_the_rewritten_and_rechained_forgery(tmp_path: Path, no_default_key: None) -> None:
    signer = SoftwareSigner("cli-forge")
    trace = tmp_path / "t.jsonl"
    _signed_trace(trace, signer)
    _forge(trace, event_index=2, key="i", value=-1)

    result = runner.invoke(app, ["audit", "verify", str(trace), "--pubkey", signer.public_raw().hex()])

    assert result.exit_code == 1, result.output
    assert "re-chained" in result.output
    # A broken trace must not be described as "unsigned": the signature was never evaluated.
    assert "not evaluated" in result.output
    assert "integrity since sealing only" not in result.output


def test_cli_audit_pubkey_prints_the_key_a_third_party_needs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(seal_mod.KEY_ENV, "audit-pubkey-test-secret")
    expected = seal_mod.KeychainSigner.load()
    assert expected is not None

    result = runner.invoke(app, ["audit", "pubkey"])

    assert result.exit_code == 0, result.output
    assert expected.public_raw().hex() in result.output
    assert expected.fingerprint in result.output
    assert "audit-pubkey-test-secret" not in result.output  # the secret never appears


def test_cli_audit_pubkey_without_an_operator_key_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(seal_mod.KEY_ENV, raising=False)
    monkeypatch.setattr(seal_mod, "KEY_PATH", tmp_path / "no-such-key")

    result = runner.invoke(app, ["audit", "pubkey"])

    assert result.exit_code == 1
