"""VIGIL_CHAOS injects real faults into a real run.

The setting was declared, documented and read by nothing until 29 Nov. The settings-coverage test counted
it as read because the NAME appeared in a docstring of dispatch.py, and ``self.chaos`` (the dispatcher's
own attribute) matched the ``.chaos`` pattern. So "fault injection is one environment variable away" was
true only of the tests, which built their wrappers by hand. These tests drive a run through
``build_run``, the composition root every entry point uses, and observe the fault in the result.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from vigil.config import load_settings
from vigil.errors import ConfigError
from vigil.forge.fake import FixtureForge, load_fixture
from vigil.models import Trigger
from vigil.runs import build_run
from vigil.runtime import ToolDeps


def _build(tmp_path: Path, chaos: str, *, mode: str = "replay") -> tuple[Any, FixtureForge]:
    fx = load_fixture("fx03")
    forge = FixtureForge(fx)
    wired = build_run(
        settings=load_settings({"VIGIL_HOME": str(tmp_path / "home"), "VIGIL_CHAOS": chaos}),
        trigger=Trigger(kind="eval", repo=fx.repo, pr=fx.pr, head_sha=fx.head_sha, mode=mode),
        deps=ToolDeps(forge=forge),
        trace_path=tmp_path / "run.jsonl",
    )
    return wired, forge


def test_a_model_outage_from_VIGIL_CHAOS_degrades_the_run_and_it_still_posts(tmp_path: Path) -> None:
    wired, forge = _build(tmp_path, "llm:permanent@0")
    summary = asyncio.run(wired.drive())
    state = wired.ctx.state
    assert "chaos_active" in state.reasons, f"an injected run must say so: {state.reasons}"
    assert "llm" in list(state.degraded_caps), f"the outage must be recorded: {state.degraded_caps}"
    assert summary["status"] in ("done", "degraded"), summary.get("status")
    assert any(f.rule_id == "A-SEC-SQL-STRING" for f in state.findings), "the analyzers must still find it"
    assert len(forge.submitted) == 1, "exactly one review is still posted"
    assert list(getattr(forge, "pushed", []) or []) == [], "a fault never causes a push"


def test_without_VIGIL_CHAOS_the_same_run_is_untouched(tmp_path: Path) -> None:
    wired, _ = _build(tmp_path, "")
    asyncio.run(wired.drive())
    state = wired.ctx.state
    assert "chaos_active" not in state.reasons
    assert "llm" not in list(state.degraded_caps), "replay answers from the committed cassettes"


def test_a_forge_fault_from_VIGIL_CHAOS_reaches_the_named_method(tmp_path: Path) -> None:
    wired, _ = _build(tmp_path, "forge.get_pr:permanent@0")
    asyncio.run(wired.drive())
    state = wired.ctx.state
    assert "chaos_active" in state.reasons
    assert state.review is None or getattr(state.review, "state", "") != "SUBMITTED", (
        "a run that could not read the diff must not post a review of it"
    )


@pytest.mark.parametrize(
    "spec",
    ["banana", "llm:explode", "forge:transient", "llm@-1", "forge.not_a_method"],
)
def test_a_malformed_VIGIL_CHAOS_is_refused_before_the_run_starts(tmp_path: Path, spec: str) -> None:
    with pytest.raises(ConfigError) as info:
        _build(tmp_path, spec)
    assert info.value.key == "VIGIL_CHAOS"
