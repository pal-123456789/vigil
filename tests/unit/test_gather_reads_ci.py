"""GATHER must actually read CI: the policy engine has to know the head before the sha-bearing call.

Every run's `get_ci_state` was DENIED by R-TARGET ("target outside this run") because the PR snapshot
was still local when the CI read was dispatched, so the policy context had no head sha. `ci_state` was
"unknown" in every trace, the shipped evidence included. Found on 29 Nov by a live GitHub run.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path

from vigil.config import load_settings
from vigil.forge.fake import Fixture, FixtureForge, load_fixture
from vigil.models import Trigger
from vigil.runs import build_run
from vigil.runtime import ToolDeps


def _events(fixture: Fixture) -> list[dict]:
    path = Path(tempfile.mkdtemp()) / "run.jsonl"
    wired = build_run(
        settings=load_settings({}),
        trigger=Trigger(
            kind="eval", repo=fixture.repo, pr=fixture.pr, head_sha=fixture.head_sha, mode="offline"
        ),
        deps=ToolDeps(forge=FixtureForge(fixture)),
        trace_path=path,
    )
    asyncio.run(wired.drive())
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def test_the_ci_read_is_allowed_and_its_state_recorded() -> None:
    fx = load_fixture("fx01")
    events = _events(fx)
    decision = next(
        e["data"] for e in events if e["kind"] == "policy_decision" and e["data"]["tool"] == "get_ci_state"
    )
    assert decision["decision"] == "ALLOW", decision
    gather = next(e["data"] for e in events if e["kind"] == "gather")
    assert gather["ci_state"] == fx.ci_state().state != "unknown", gather


def test_a_failing_ci_is_seen_as_failing() -> None:
    fx = load_fixture("fx01")
    data = dict(fx.data)
    data["ci"] = {"state": "failure", "jobs": [{"id": 3, "name": "tests", "log_tail": "AssertionError"}]}
    gather = next(e["data"] for e in _events(Fixture(data)) if e["kind"] == "gather")
    assert gather["ci_state"] == "failure"


def test_an_unrecognised_ci_state_degrades_to_none_instead_of_raising() -> None:
    data = dict(load_fixture("fx01").data)
    data["ci"] = {"state": "weird"}
    assert Fixture(data).ci_state().state == "none"
