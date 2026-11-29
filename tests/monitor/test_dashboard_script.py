"""Mission Control's page script must PARSE -- one syntax error makes the whole dashboard dead.

Until 29 Nov the KILL ALL handler read `fetch(url, {...}, body: ...)`. That is a SyntaxError, and a
syntax error stops the ENTIRE script: the run list never loaded, the live stream never connected, the
kill buttons never worked, and the page sat on "connecting..." forever. The route tests (curl) all
passed, because they never executed the page. This test parses the script with node, and checks the
controls a judge expects are wired to the real routes.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from vigil.monitor.server import INDEX_HTML


def _script() -> str:
    match = re.search(r"<script>(.*?)</script>", INDEX_HTML, re.S)
    assert match, "the dashboard must carry its script inline (no build step)"
    return match.group(1)


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_dashboard_script_is_valid_javascript(tmp_path: Path) -> None:
    path = tmp_path / "dashboard.js"
    path.write_text(_script(), encoding="utf-8")
    result = subprocess.run(["node", "--check", str(path)], capture_output=True, text=True, timeout=30)  # noqa: S603, S607
    assert result.returncode == 0, result.stderr


def test_the_controls_are_wired_to_the_real_routes() -> None:
    script = _script()
    assert "'/kill-all'" in script, "KILL ALL"
    assert "/runs/${encodeURIComponent(selected)}/kill" in script, "a per-run kill button"
    assert "/runs/${encodeURIComponent(selected)}/verify" in script, "verify the chain from the dashboard"
    assert "new EventSource(`/events?run=" in script, "the live stream"
    assert "'X-Vigil-Kill': '1'" in script, "the intent header the kill routes require"
    for kind in ("compensation_write", "review_discarded", "kill_requested"):
        assert kind in script, f"the kill story is highlighted: {kind}"


def test_trace_only_runs_are_listed_with_their_identity(tmp_path: Path) -> None:
    """The tailer read nothing from run_start, so every trace-only run was listed as `#0`."""
    import asyncio
    import json

    from fastapi.testclient import TestClient

    from vigil.cancel import CancelRegistry
    from vigil.config import load_settings
    from vigil.forge.fake import FixtureForge, load_fixture
    from vigil.models import Trigger
    from vigil.monitor import EventBus, RunManager
    from vigil.monitor.server import create_app
    from vigil.runs import build_run
    from vigil.runtime import ToolDeps

    fx = load_fixture("fx01")
    traces = tmp_path / "traces"
    wired = build_run(
        settings=load_settings({}),
        trigger=Trigger(kind="cli", repo=fx.repo, pr=fx.pr, head_sha=fx.head_sha, mode="offline"),
        deps=ToolDeps(forge=FixtureForge(fx)),
        trace_path=traces / "one" / "run.jsonl",
    )
    asyncio.run(wired.drive())
    app = create_app(bus=EventBus(), manager=RunManager(CancelRegistry()), traces_dir=traces, home=tmp_path)
    # A loopback peer (reads are loopback-only), and TestClient so the lifespan tailer runs.
    with TestClient(app, base_url="http://127.0.0.1:8700", client=("127.0.0.1", 50000)) as client:
        rows = []
        for _ in range(50):
            rows = client.get("/runs").json()["runs"]
            if rows and rows[0].get("status") == "done":
                break
            import time

            time.sleep(0.1)
        row = next(r for r in rows if r["run_id"] == wired.run_id)
        assert (row["repo"], row["pr"], row["status"]) == (fx.repo, fx.pr, "done"), json.dumps(row)
        assert row["sealed"] is True and row["review_state"] == "submitted"
        verdict = client.get(f"/runs/{wired.run_id}/verify").json()
        assert verdict["ok"] and verdict["sealed"]
