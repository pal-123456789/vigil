"""A run seals its trace with the operator's key when one exists.

`KeychainSigner`, `pick_signer`, `vigil audit pubkey` and `audit verify --require-signature` all
existed, and `Orchestrator.finish` sealed with NO signer: an operator who provisioned a key still
produced unsigned traces, and "who sealed this?" could never be answered by any real run. These tests
drive the real pipeline and verify the result with the real verifier.

The key paths are pointed into a temporary home by tests/conftest.py, so nothing here can touch the
developer's real key.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from typer.testing import CliRunner

from vigil.config import load_settings
from vigil.forge.fake import FixtureForge, load_fixture
from vigil.models import Trigger
from vigil.runs import build_run
from vigil.runtime import ToolDeps
from vigil.security import seal
from vigil.trace.writer import verify_file


def _run(tmp_path: Path, name: str = "run.jsonl") -> tuple[dict[str, Any], Path, list[dict[str, Any]]]:
    fx = load_fixture("fx01")
    path = tmp_path / name
    wired = build_run(
        settings=load_settings({}),
        trigger=Trigger(kind="eval", repo=fx.repo, pr=fx.pr, head_sha=fx.head_sha, mode="offline"),
        deps=ToolDeps(forge=FixtureForge(fx)),
        trace_path=path,
    )
    summary = asyncio.run(wired.drive())
    events = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]
    return summary, path, events


def _of(events: list[dict[str, Any]], kind: str) -> dict[str, Any]:
    return next(e["data"] for e in events if e["kind"] == kind)


def test_with_no_key_the_seal_is_honestly_unsigned(tmp_path: Path) -> None:
    summary, path, events = _run(tmp_path)
    assert _of(events, "seal")["key_kind"] == "none"
    assert _of(events, "run_start")["pubkey"] == ""
    assert not any(r.startswith("seal_unsigned") for r in summary["reasons"]), "no key is not a problem"
    assert verify_file(path)["signature_status"] == "unsigned"


def test_with_an_operator_key_every_run_is_signed_and_verifies(tmp_path: Path) -> None:
    signer = seal.generate_operator_key()
    pub = signer.public_raw()
    _, path, events = _run(tmp_path)

    sealed = _of(events, "seal")
    assert sealed["key_kind"] == "ed25519" and sealed["sig"], sealed
    assert sealed["pubkey_fp"] == seal.fingerprint_of(pub)
    assert _of(events, "run_start")["pubkey"] == pub.hex(), "the trace declares its key at the start"

    verdict = verify_file(path, pubkey=pub)
    assert verdict["ok"] and verdict["signature_status"] == "valid", verdict

    other = seal.SoftwareSigner("someone else").public_raw()
    assert verify_file(path, pubkey=other)["signature_status"] == "wrong_key"


def test_two_signed_offline_runs_are_still_byte_identical(tmp_path: Path) -> None:
    """Ed25519 signatures are deterministic, so signing must not cost the determinism claim."""
    seal.generate_operator_key()
    _, a, _ = _run(tmp_path, "a.jsonl")
    _, b, _ = _run(tmp_path, "b.jsonl")
    assert a.read_bytes() == b.read_bytes()


def test_a_readable_by_others_key_is_refused_and_the_run_says_so(tmp_path: Path) -> None:
    seal.generate_operator_key()
    seal.KEY_PATH.chmod(0o644)
    summary, _, events = _run(tmp_path)
    assert _of(events, "seal")["key_kind"] == "none", "a world-readable key must never be trusted"
    assert "seal_unsigned:insecure_key_mode" in summary["reasons"], summary["reasons"]
    assert summary["status"] == "done", "an unusable key must not stop the review"


def test_keygen_creates_a_private_key_once_and_never_replaces_it() -> None:
    from vigil.cli.main import app

    runner = CliRunner()
    first = runner.invoke(app, ["audit", "keygen"])
    assert first.exit_code == 0, first.output
    assert seal.KEY_PATH.stat().st_mode & 0o777 == 0o600
    assert (seal.KEY_PATH.parent.stat().st_mode & 0o077) == 0, (
        "the key directory must not be group/world-open"
    )
    before = seal.KEY_PATH.read_bytes()

    second = runner.invoke(app, ["audit", "keygen"])
    assert second.exit_code == 1 and "refusing to replace" in second.output
    assert seal.KEY_PATH.read_bytes() == before, "an existing signing key must never be overwritten"

    shown = runner.invoke(app, ["audit", "pubkey"])
    fingerprint = seal.fingerprint_of(seal.KeychainSigner.load().public_raw())  # type: ignore[union-attr]
    assert fingerprint in shown.output and fingerprint in first.output
