"""`vigil resume`: a durable run interrupted by a crash continues from its newest verified checkpoint.

A crash is simulated with a BaseException the orchestrator deliberately does not catch (as a killed
process would leave things): the run row stays `running`, the trace stays unsealed, and the effects ledger
holds whatever the dying attempt managed to record. The obligations checked here:

* the SAME trace continues -- one chain across attempts, with `run_resumed` -- and still verifies;
* no write is repeated: a staged review the crashed attempt FINISHED is reused from the ledger, and one it
  left IN DOUBT is found on the forge by the run's marker;
* exactly one review is created and exactly one submitted;
* a run a live process still owns is refused, as is a finished or unknown one.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from vigil.clock import SystemClock
from vigil.config import load_settings
from vigil.forge.fake import FixtureForge, load_fixture
from vigil.models import Trigger
from vigil.runs import RunNotResumable, build_run, resume_run
from vigil.runtime import ToolDeps
from vigil.store.sqlite import SqliteRunStore
from vigil.trace.writer import verify_file


class Crash(BaseException):
    """What a dying process looks like to the code above it: not an Exception, not handled."""


def _settings(home: Path) -> Any:
    return load_settings({"VIGIL_HOME": str(home)})


def _start(home: Path, forge: FixtureForge) -> Any:
    fx = forge.fixture
    return build_run(
        settings=_settings(home),
        trigger=Trigger(kind="eval", repo=fx.repo, pr=fx.pr, head_sha=fx.head_sha, mode="offline"),
        deps=ToolDeps(forge=forge),
        trace_path=home / "run.jsonl",
        durable=True,
    )


def _crash_run(home: Path, forge: FixtureForge) -> str:
    wired = _start(home, forge)
    with pytest.raises(Crash):
        asyncio.run(wired.drive())
    return wired.run_id


def _resume(home: Path, run_id: str, forge: FixtureForge) -> tuple[dict[str, Any], Any]:
    wired = resume_run(settings=_settings(home), run_id=run_id, deps=ToolDeps(forge=forge))
    return asyncio.run(wired.drive()), wired


def _store(home: Path) -> SqliteRunStore:
    return SqliteRunStore.from_settings(_settings(home), SystemClock(), path=home / "vigil.db")


def _events(path: Path) -> list[dict[str, Any]]:
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def test_a_crash_between_phases_is_resumed_to_a_single_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vigil.phases.verify import VerifyPhase

    original = VerifyPhase.run
    calls = {"n": 0}

    async def crash_once(self: Any, ctx: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            raise Crash("power cut during VERIFY")
        return await original(self, ctx)

    monkeypatch.setattr(VerifyPhase, "run", crash_once)
    forge = FixtureForge(load_fixture("fx01"))
    rid = _crash_run(tmp_path, forge)

    store = _store(tmp_path)
    assert store.load(rid).status == "running", "a crashed run is still recorded as running"
    store.close()
    assert not verify_file(tmp_path / "run.jsonl")["sealed"]

    summary, wired = _resume(tmp_path, rid, forge)
    assert summary["status"] == "done", summary
    assert forge.called("create_pending_review") == 1 and len(forge.submitted) == 1
    verdict = verify_file(wired.trace_path)
    assert verdict["ok"] and verdict["sealed"], verdict
    events = _events(wired.trace_path)
    resumed = [e["data"] for e in events if e["kind"] == "run_resumed"]
    assert resumed == [{"from_phase": "VERIFY", "attempt": 2}], resumed
    assert sum(1 for e in events if e["kind"] == "run_start") == 1, "one run, one chain"
    store = _store(tmp_path)
    record = store.load(rid)
    assert record.status == "completed" and record.attempt == 2, (record.status, record.attempt)
    store.close()


def test_a_write_the_crashed_attempt_finished_is_not_repeated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Crash AFTER the stage effect was recorded, BEFORE ACT's checkpoint: resume restarts ACT."""
    from vigil.phases.act import ActPhase

    original = ActPhase.run
    calls = {"n": 0}

    async def finish_then_crash(self: Any, ctx: Any) -> Any:
        out = await original(self, ctx)
        calls["n"] += 1
        if calls["n"] == 1:
            raise Crash("crash right after the review was staged")
        return out

    monkeypatch.setattr(ActPhase, "run", finish_then_crash)
    forge = FixtureForge(load_fixture("fx01"))
    rid = _crash_run(tmp_path, forge)
    assert forge.called("create_pending_review") == 1

    summary, wired = _resume(tmp_path, rid, forge)
    assert summary["status"] == "done"
    assert forge.called("create_pending_review") == 1, "the staged review must be REUSED, not staged again"
    assert len(forge.submitted) == 1 and forge.submitted[0]["id"] == "rev_1"
    skipped = [
        e["data"]
        for e in _events(wired.trace_path)
        if e["kind"] == "tool_call" and e["data"].get("status") == "skipped"
    ]
    assert any(d["tool"] == "stage_review" for d in skipped), skipped


def test_a_write_left_in_doubt_is_reconciled_on_the_forge_by_marker(tmp_path: Path) -> None:
    """The process dies INSIDE the stage call: the forge created the review, the ledger says pending."""

    class DiesMidWrite(FixtureForge):
        deaths = 0

        async def create_pending_review(self, draft: Any) -> Any:
            handle = await super().create_pending_review(draft)
            if DiesMidWrite.deaths == 0:
                DiesMidWrite.deaths += 1
                raise Crash("killed after the forge accepted the review, before the answer was recorded")
            return handle

    forge = DiesMidWrite(load_fixture("fx01"))
    rid = _crash_run(tmp_path, forge)
    store = _store(tmp_path)
    pending = [e for e in store.list_effects(rid) if e.tool == "stage_review"]
    store.close()
    assert pending and pending[0].status == "pending", "precondition: the write is in doubt"

    summary, wired = _resume(tmp_path, rid, forge)
    assert summary["status"] == "done"
    assert forge.called("find_pending_reviews") >= 1, "the in-doubt write must be reconciled with the forge"
    assert forge.called("create_pending_review") == 1, "and NOT repeated"
    assert len(forge.submitted) == 1
    reconciled = [
        e["data"]
        for e in _events(wired.trace_path)
        if e["kind"] == "tool_call" and e["data"].get("status") == "skipped"
    ]
    assert any(d["tool"] == "stage_review" for d in reconciled)


def test_a_run_a_live_process_owns_is_never_taken_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vigil.phases.verify import VerifyPhase

    async def crash(self: Any, ctx: Any) -> Any:
        raise Crash("x")

    monkeypatch.setattr(VerifyPhase, "run", crash)
    forge = FixtureForge(load_fixture("fx01"))
    rid = _crash_run(tmp_path, forge)
    store = _store(tmp_path)
    store.bump_attempt(rid, owner=999_999, ttl_s=60)  # another process, alive for a minute
    store.close()
    with pytest.raises(RunNotResumable, match="live process"):
        resume_run(settings=_settings(tmp_path), run_id=rid, deps=ToolDeps(forge=forge))


def test_a_finished_or_unknown_run_is_refused(tmp_path: Path) -> None:
    forge = FixtureForge(load_fixture("fx01"))
    wired = _start(tmp_path, forge)
    asyncio.run(wired.drive())
    with pytest.raises(RunNotResumable, match="already finished"):
        resume_run(settings=_settings(tmp_path), run_id=wired.run_id, deps=ToolDeps(forge=forge))
    with pytest.raises(RunNotResumable, match="no such durable run"):
        resume_run(settings=_settings(tmp_path), run_id="r_0000000000000000", deps=ToolDeps(forge=forge))


def test_a_durable_run_holds_a_lease_that_its_finish_releases(tmp_path: Path) -> None:
    forge = FixtureForge(load_fixture("fx01"))
    wired = _start(tmp_path, forge)
    store = _store(tmp_path)
    assert store.lease_is_live(wired.run_id), "a running durable run owns a lease"
    asyncio.run(wired.drive())
    assert not store.lease_is_live(wired.run_id), "a finished run is owned by nobody"
    store.close()
