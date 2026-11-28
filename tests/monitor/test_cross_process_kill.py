"""A dashboard kill must reach a run that lives in ANOTHER process (handoff §5, gap 2).

Every ``vigil run`` owns its own ``CancelRegistry``; the monitor's ``RunManager`` holds different tokens, so
``POST /runs/{id}/kill`` for a run started in another terminal used to be a flat 404 and the run kept going.
The channel that crosses a process boundary already existed (the per-run kill file, polled every 200 ms by
the run's own watchdog); the route now uses it.

What each test protects:

* the kill is delivered end to end, through the file, into a registry the server has never seen;
* the route only writes a kill file for a run that exists AND is still running, because a stale file would
  kill the NEXT run to reuse the id (ids are deterministic in offline mode);
* the answer is honest: 202 "requested", never a 200 "fired" for something the server did not do.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx

from vigil.cancel import CancelRegistry
from vigil.clock import FixedClock
from vigil.monitor.active import RunManager
from vigil.monitor.bus import EventBus
from vigil.monitor.channels import ChannelPoller, kill_path
from vigil.monitor.server import create_app
from vigil.trace.writer import TraceWriter

RUN_ID = "r_aaaaaaaaaaaaaaaa"
HEADERS = {"X-Vigil-Kill": "1", "Origin": "http://127.0.0.1"}


def _trace(traces: Path, run_id: str = RUN_ID, *, sealed: bool) -> Path:
    traces.mkdir(parents=True, exist_ok=True)
    path = traces / f"{run_id}.jsonl"
    writer = TraceWriter(path, run_id=run_id, clock=FixedClock(0))
    writer.record("phase_enter", "ANALYZE", {"phase": "ANALYZE"})
    if sealed:
        writer.seal("completed")
    else:
        writer.close()
    return path


def _post(home: Path, traces: Path, path: str, headers: dict[str, str] | None = None) -> httpx.Response:
    app = create_app(bus=EventBus(), manager=RunManager(), traces_dir=traces, home=home)
    transport = httpx.ASGITransport(app=app)

    async def go() -> httpx.Response:
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            return await client.post(path, json={"reason": "stop it"}, headers=headers or HEADERS, timeout=5)

    return asyncio.run(go())


def test_a_run_in_another_process_is_killed_through_the_per_run_kill_file(tmp_path: Path) -> None:
    home, traces = tmp_path / "home", tmp_path / "traces"
    _trace(traces, sealed=False)

    response = _post(home, traces, f"/runs/{RUN_ID}/kill")

    assert response.status_code == 202, response.text
    body: dict[str, Any] = response.json()
    assert body["result"] == "requested" and body["via"] == "kill_file"
    assert kill_path(home, RUN_ID).read_text(encoding="utf-8") == "stop it"

    # The run's side: a DIFFERENT registry the server has never heard of, polled the way the run's
    # watchdog polls it. This is the whole point: the kill crossed the process boundary.
    async def run_side() -> bool:
        cancels = CancelRegistry()
        token = cancels.new_run(RUN_ID)
        fired = ChannelPoller(home=home, cancels=cancels).poll([RUN_ID])
        assert fired == [(RUN_ID, "kill_file")]
        return bool(token.fired)

    assert asyncio.run(run_side()) is True
    assert not kill_path(home, RUN_ID).exists(), (
        "the channel must be consumed, or the next run with this id dies"
    )


def test_an_unknown_run_is_a_404_and_writes_no_kill_file(tmp_path: Path) -> None:
    home, traces = tmp_path / "home", tmp_path / "traces"
    traces.mkdir()

    response = _post(home, traces, "/runs/r_bbbbbbbbbbbbbbbb/kill")

    assert response.status_code == 404
    assert not (home / "kill").exists()


def test_a_finished_run_is_a_409_and_writes_no_kill_file(tmp_path: Path) -> None:
    """Writing one would leave a landmine for the next run that reuses this id."""
    home, traces = tmp_path / "home", tmp_path / "traces"
    _trace(traces, sealed=True)

    response = _post(home, traces, f"/runs/{RUN_ID}/kill")

    assert response.status_code == 409
    assert not kill_path(home, RUN_ID).exists()


def test_a_run_id_that_tries_to_escape_the_directory_is_refused_without_writing_anything(
    tmp_path: Path,
) -> None:
    home, traces = tmp_path / "home", tmp_path / "traces"
    _trace(traces, sealed=False)
    outside = tmp_path / "escaped"

    for bad in ("..%2F..%2Fescaped", "r_x%2F..%2F..%2Fescaped", "r_a.b"):
        response = _post(home, traces, f"/runs/{bad}/kill")
        assert response.status_code in (404, 422), (bad, response.status_code)
    assert not outside.exists()
    assert not (home / "kill").exists()


def test_the_cross_process_path_still_needs_proof_of_intent(tmp_path: Path) -> None:
    home, traces = tmp_path / "home", tmp_path / "traces"
    _trace(traces, sealed=False)

    response = _post(home, traces, f"/runs/{RUN_ID}/kill", headers={"Origin": "http://127.0.0.1"})

    assert response.status_code == 403
    assert not kill_path(home, RUN_ID).exists()


def test_a_cross_origin_post_cannot_use_the_cross_process_path(tmp_path: Path) -> None:
    home, traces = tmp_path / "home", tmp_path / "traces"
    _trace(traces, sealed=False)

    response = _post(
        home, traces, f"/runs/{RUN_ID}/kill", headers={"X-Vigil-Kill": "1", "Origin": "http://evil.example"}
    )

    assert response.status_code == 403
    assert not kill_path(home, RUN_ID).exists()
