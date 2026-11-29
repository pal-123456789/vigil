"""A phase's reasons are appended to the run's, never written over them.

``RunContext.reasons`` promised "reasons are never removed (they justify the status)", but a phase that
returned ``{"reasons": [...]}`` in its patch went through ``apply_patch``, which REPLACED the list. Found on
29 Nov when a VIGIL_CHAOS run that escalated in GATHER lost its ``chaos_active`` reason; the same path
dropped ``unsigned`` from every keyless run that escalated.
"""

from __future__ import annotations

from pathlib import Path

from vigil.config import load_settings
from vigil.forge.fake import FixtureForge, load_fixture
from vigil.models import Trigger
from vigil.runs import build_run
from vigil.runtime import ToolDeps


def test_a_phase_patch_appends_reasons_instead_of_replacing_them(tmp_path: Path) -> None:
    fx = load_fixture("fx03")
    wired = build_run(
        settings=load_settings({"VIGIL_HOME": str(tmp_path)}),
        trigger=Trigger(kind="eval", repo=fx.repo, pr=fx.pr, head_sha=fx.head_sha, mode="offline"),
        deps=ToolDeps(forge=FixtureForge(fx)),
        trace_path=tmp_path / "run.jsonl",
    )
    ctx = wired.ctx
    ctx.reasons("recorded_earlier")
    ctx.apply_patch("GATHER", {"reasons": ["get_pr:error"]})
    assert ctx.state.reasons[-2:] == ["recorded_earlier", "get_pr:error"], ctx.state.reasons
    ctx.apply_patch("GATHER", {"reasons": ["get_pr:error"]})
    assert ctx.state.reasons.count("get_pr:error") == 1, "a repeated reason is recorded once"
