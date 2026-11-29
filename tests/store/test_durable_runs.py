"""Durable runs: the store a production run actually writes (checkpoints, effects ledger, status).

Until 29 Nov no entry point passed a store to `build_run`, so the effects ledger and the checkpoints
existed only in unit tests -- and the orchestrator called `save_checkpoint` with parameters the real
store does not have (`seq=`, `state_json=`, `trace_seq=None`), so the first production checkpoint would
have raised and been recorded as `checkpoint_failed`. These tests drive the real pipeline against the
real SQLite store.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from vigil.clock import FixedClock
from vigil.config import load_settings
from vigil.forge.fake import FixtureForge, load_fixture
from vigil.models import Trigger
from vigil.runs import build_run, limits_from_settings
from vigil.runtime import ToolDeps
from vigil.store.sqlite import SqliteRunStore


def _trigger(name: str = "fx01") -> tuple[Trigger, Any]:
    fx = load_fixture(name)
    return Trigger(kind="eval", repo=fx.repo, pr=fx.pr, head_sha=fx.head_sha, mode="offline"), fx


def test_an_explicit_store_receives_real_checkpoints_not_checkpoint_failed(tmp_path: Path) -> None:
    """The red test for the signature mismatch: it uses only the API the previous code already had."""
    trigger, fx = _trigger()
    settings = load_settings({})
    store = SqliteRunStore.from_settings(settings, FixedClock(), path=tmp_path / "vigil.db")
    rid = "r_0123456789abcdef"
    store.create_run(trigger, limits_from_settings(settings), trace_path=tmp_path / "run.jsonl", run_id=rid)
    wired = build_run(
        settings=settings,
        trigger=trigger,
        deps=ToolDeps(forge=FixtureForge(fx)),
        trace_path=tmp_path / "run.jsonl",
        store=store,
        run_id=rid,
    )
    summary = asyncio.run(wired.drive())
    assert not [r for r in summary["reasons"] if r.startswith("checkpoint_failed")], summary["reasons"]
    checkpoints = store.list_checkpoints(rid)
    assert len(checkpoints) >= 7, f"one checkpoint per transition, got {len(checkpoints)}"
    store.close()


def _durable(tmp_path: Path, name: str = "fx01", forge: Any = None) -> tuple[dict[str, Any], Any, Path]:
    trigger, fx = _trigger(name)
    home = tmp_path / "home"
    settings = load_settings({"VIGIL_HOME": str(home)})
    wired = build_run(
        settings=settings,
        trigger=trigger,
        deps=ToolDeps(forge=forge or FixtureForge(fx)),
        trace_path=tmp_path / f"{name}.jsonl",
        durable=True,
    )
    if forge is not None:
        forge.token = wired.cancel
    summary = asyncio.run(wired.drive())
    return summary, wired, home / "vigil.db"


def test_a_durable_run_is_recorded_end_to_end(tmp_path: Path) -> None:
    summary, wired, db = _durable(tmp_path)
    assert summary["status"] == "done"
    store = SqliteRunStore.from_settings(load_settings({}), FixedClock(), path=db)
    record = store.load(wired.run_id)
    assert record.status == "completed", record.status
    assert len(store.list_checkpoints(wired.run_id)) >= 7
    effects = {e.tool: e.status for e in store.list_effects(wired.run_id)}
    assert effects.get("stage_review") == "done" and effects.get("submit_review") == "done", effects
    store.close()


def test_the_same_head_is_never_reviewed_twice_in_durable_mode(tmp_path: Path) -> None:
    from vigil.runs import RunAlreadyRecorded

    _durable(tmp_path)
    second_trace = tmp_path / "again.jsonl"
    trigger, fx = _trigger()
    with pytest.raises(RunAlreadyRecorded):
        build_run(
            settings=load_settings({"VIGIL_HOME": str(tmp_path / "home")}),
            trigger=trigger,
            deps=ToolDeps(forge=FixtureForge(fx)),
            trace_path=second_trace,
            durable=True,
        )
    assert not second_trace.exists(), "a refused duplicate must not even open a trace"


def test_a_plain_run_creates_no_database(tmp_path: Path) -> None:
    trigger, fx = _trigger()
    home = tmp_path / "home"
    wired = build_run(
        settings=load_settings({"VIGIL_HOME": str(home)}),
        trigger=trigger,
        deps=ToolDeps(forge=FixtureForge(fx)),
        trace_path=tmp_path / "run.jsonl",
    )
    asyncio.run(wired.drive())
    assert not (home / "vigil.db").exists()


def test_a_killed_durable_run_is_recorded_as_aborted_with_its_withdrawal(tmp_path: Path) -> None:
    class _KillOnStage(FixtureForge):
        token: Any = None

        async def create_pending_review(self, draft: Any) -> Any:
            handle = await super().create_pending_review(draft)
            self.token.fire("operator pressed KILL", "cli", actor="test")
            return handle

    forge = _KillOnStage(load_fixture("fx01"))
    summary, wired, db = _durable(tmp_path, forge=forge)
    assert summary["status"] == "aborted"
    store = SqliteRunStore.from_settings(load_settings({}), FixedClock(), path=db)
    assert store.load(wired.run_id).status == "aborted"
    effects = {e.tool: e.status for e in store.list_effects(wired.run_id)}
    assert effects.get("discard_review") == "done", effects
    store.close()
    events = [json.loads(x) for x in Path(wired.trace_path).read_text(encoding="utf-8").splitlines() if x]
    assert any(e["kind"] == "review_discarded" for e in events)
