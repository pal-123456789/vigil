"""A model finding that passes the grounding gate says so: `grounded: true` on the finding itself.

The gate returned its verdict as a separate list and never wrote it back, so every model finding
carried `grounded: false` -- including the ones it had just proven -- and the field could not be used as
evidence that the gate ran. The showcase page listed this as an open observation.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path

from vigil.config import load_settings
from vigil.forge.fake import FixtureForge, load_fixture
from vigil.models import Trigger
from vigil.runs import build_run
from vigil.runtime import ToolDeps


def _replay_findings(monkeypatch=None) -> tuple[list, list[dict]]:  # type: ignore[no-untyped-def]
    fx = load_fixture("fx03")
    path = Path(tempfile.mkdtemp()) / "run.jsonl"
    wired = build_run(
        settings=load_settings({}),
        trigger=Trigger(kind="eval", repo=fx.repo, pr=fx.pr, head_sha=fx.head_sha, mode="replay"),
        deps=ToolDeps(forge=FixtureForge(fx)),
        trace_path=path,
    )
    asyncio.run(wired.drive())
    events = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]
    return list(wired.ctx.state.findings), events


def test_every_model_finding_that_survived_the_gate_is_marked_grounded() -> None:
    findings, events = _replay_findings()
    model = [f for f in findings if str(f.source) == "llm"]
    assert model, "precondition: the fx03 cassette yields model findings"
    assert all(f.grounded for f in model), [(f.title, f.grounded) for f in model]
    traced = [e["data"] for e in events if e["kind"] == "finding" and e["data"].get("analyzer") == "llm"]
    assert traced and all(d["grounded"] is True for d in traced), "the trace must carry the verdict too"


def test_with_the_gate_ablated_nothing_is_marked_grounded(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("VIGIL_ABLATE_GROUNDING", "1")
    findings, _ = _replay_findings()
    assert all(not f.grounded for f in findings if str(f.source) == "llm")
