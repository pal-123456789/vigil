"""The two gaps the audit left open: the seal was never validated, and the kill routes could not fire.

Both were recorded as open rather than quietly dropped, and both are closed here with tests that fail
against the previous code.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

import httpx

from vigil.events import body_of
from vigil.monitor.active import RunManager
from vigil.monitor.bus import EventBus
from vigil.monitor.server import create_app
from vigil.trace.writer import verify_file
from vigil.util.canon import canon

GENESIS = "847e4febfe1c429a14d7a66675ec721211b2e9487306986f7c1060f8d80766db"


def _trace(tmp_path: Path, name: str = "t.jsonl") -> Path:
    """A genuine sealed trace from the committed evidence."""
    src = Path("evidence/review/run.jsonl")
    dst = tmp_path / name
    dst.write_bytes(src.read_bytes())
    return dst


def _relink(rows: list[dict]) -> None:
    """Recompute every hash so the chain is internally consistent and only the SEAL is wrong."""
    prev = GENESIS
    for row in rows:
        row["prev"] = prev
        row["hash"] = hashlib.sha256((prev + canon(body_of(row)).decode()).encode()).hexdigest()
        prev = row["hash"]


def _write(tmp_path: Path, name: str, rows: list[dict]) -> Path:
    p = tmp_path / name
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return p


def _rows(path: Path) -> list[dict]:
    return [json.loads(ln) for ln in path.read_text().splitlines() if ln.strip()]


# --------------------------------------------------------------------------- #
# the seal is now validated, not merely recorded
# --------------------------------------------------------------------------- #
def test_a_genuine_trace_verifies_and_reports_its_signature_state(tmp_path: Path) -> None:
    verdict = verify_file(_trace(tmp_path))
    assert verdict["ok"] is True
    assert verdict["sealed"] is True
    # the shipped trace has no key, and the result must SAY so rather than let a caller infer authorship
    assert verdict["signature_status"] == "unsigned"
    assert verdict["signature_checked"] is False


def test_a_seal_that_declares_the_wrong_count_is_caught(tmp_path: Path) -> None:
    """`sealed: True` used to mean only "a seal line exists". A wrong count verified like a genuine one."""
    rows = _rows(_trace(tmp_path))
    rows[-1]["data"]["n_events"] = 999
    _relink(rows)
    verdict = verify_file(_write(tmp_path, "count.jsonl", rows))
    assert verdict["ok"] is False
    assert "declares 999 events" in verdict["reason"]


def test_an_event_appended_after_the_seal_is_caught(tmp_path: Path) -> None:
    """Even a SELF-CONSISTENT forged event: the seal must be the last line."""
    rows = _rows(_trace(tmp_path))
    clone = dict(rows[-2])
    clone["seq"] = rows[-1]["seq"] + 1
    _relink([*rows, clone])
    verdict = verify_file(_write(tmp_path, "after.jsonl", [*rows, clone]))
    assert verdict["ok"] is False
    assert "event after the seal" in verdict["reason"]


def test_a_forged_signature_is_reported_as_not_checked_without_a_key(tmp_path: Path) -> None:
    """An unverifiable signature is not a false one -- but the caller must be able to tell integrity from
    authorship, so the status names the situation instead of implying the best case."""
    rows = _rows(_trace(tmp_path))
    rows[-1]["data"]["key_kind"] = "ed25519"
    rows[-1]["data"]["sig"] = "Zm9yZ2Vk"
    _relink(rows)
    verdict = verify_file(_write(tmp_path, "sig.jsonl", rows))
    assert verdict["signature_status"] == "not_checked_no_pubkey"
    assert verdict["signature_checked"] is False


def test_a_forged_signature_FAILS_when_a_key_is_supplied(tmp_path: Path) -> None:
    rows = _rows(_trace(tmp_path))
    rows[-1]["data"]["key_kind"] = "ed25519"
    rows[-1]["data"]["sig"] = "Zm9yZ2Vk"
    _relink(rows)
    verdict = verify_file(_write(tmp_path, "sig2.jsonl", rows), pubkey=b"\x00" * 32)
    assert verdict["ok"] is False
    assert verdict["signature_status"] == "invalid"
    assert "bad_signature" in verdict["reason"]


# --------------------------------------------------------------------------- #
# the kill route now delivers a real kill
# --------------------------------------------------------------------------- #
def _app(home: Path):
    return create_app(bus=EventBus(), manager=RunManager(), home=home)


def test_kill_all_with_an_empty_registry_writes_the_latch(tmp_path: Path) -> None:
    """Every run owns its own CancelRegistry, so a monitor's manager holds no tokens for a run in another
    process. The route answered 200 with an empty list anyway, which told the CLI a kill had happened and
    stopped it falling back to the kill file. That file is the cross-process channel, and it works."""
    app = _app(tmp_path)
    transport = httpx.ASGITransport(app=app)

    async def go():
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            return await client.post(
                "/kill-all",
                json={"reason": "operator"},
                headers={"X-Vigil-Kill": "1", "Origin": "http://127.0.0.1"},
                timeout=5,
            )

    response = asyncio.run(go())
    assert response.status_code == 200
    body = response.json()
    assert body["via"] == "latch", body
    assert body["runs"] == []
    latch = tmp_path / "STOP"
    assert latch.exists(), "the cross-process channel was not used"
    assert "operator" in latch.read_text(encoding="utf-8")
    assert oct(latch.stat().st_mode)[-3:] == "600", "the latch must not be world-readable"


def test_kill_all_still_refuses_without_the_intent_header(tmp_path: Path) -> None:
    """The fix must not weaken the control the route exists behind."""
    app = _app(tmp_path)
    transport = httpx.ASGITransport(app=app)

    async def go():
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            return await client.post("/kill-all", json={"reason": "x"}, timeout=5)

    response = asyncio.run(go())
    assert response.status_code == 403
    assert not (tmp_path / "STOP").exists(), "a refused kill must not write a latch"
