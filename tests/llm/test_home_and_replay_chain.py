"""VIGIL_HOME must be honoured by a run, and one personal recording must not hijack replay.

`build_run` read `settings.vigil_home`, an attribute Settings does not have (the field is `home`), so
VIGIL_HOME was ignored: an "isolated" live run recorded its cassette into the real ~/.vigil, and
`--mode replay` then preferred that directory WHOLESALE because it held one file, so every other
fixture missed. Found on 29 Nov when a second live test was silently served the first one's answer.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from vigil.config import load_settings
from vigil.errors import CassetteMiss
from vigil.forge.fake import FixtureForge, load_fixture
from vigil.llm.cassettes import Cassette, CassetteKey, CassetteStore
from vigil.models import Trigger
from vigil.runs import build_run
from vigil.runtime import ToolDeps


def test_a_run_writes_under_VIGIL_HOME(tmp_path: Path) -> None:
    home = tmp_path / "isolated"
    fx = load_fixture("fx01")
    wired = build_run(
        settings=load_settings({"VIGIL_HOME": str(home)}),
        trigger=Trigger(kind="eval", repo=fx.repo, pr=fx.pr, head_sha=fx.head_sha, mode="offline"),
        deps=ToolDeps(forge=FixtureForge(fx)),
    )
    assert wired.trace_path.is_relative_to(home), wired.trace_path


def test_VIGIL_TRACE_DIR_is_honoured_relative_to_home_or_absolute(tmp_path: Path) -> None:
    from vigil.runs import trace_dir_for

    home = tmp_path / "h"
    assert trace_dir_for(load_settings({"VIGIL_HOME": str(home)})) == home / "traces"
    assert (
        trace_dir_for(load_settings({"VIGIL_HOME": str(home), "VIGIL_TRACE_DIR": "audit"})) == home / "audit"
    )
    absolute = tmp_path / "elsewhere"
    fx = load_fixture("fx01")
    wired = build_run(
        settings=load_settings({"VIGIL_HOME": str(home), "VIGIL_TRACE_DIR": str(absolute)}),
        trigger=Trigger(kind="eval", repo=fx.repo, pr=fx.pr, head_sha=fx.head_sha, mode="offline"),
        deps=ToolDeps(forge=FixtureForge(fx)),
    )
    assert wired.trace_path.parent == absolute, wired.trace_path


def _seed_personal_store(home: Path) -> None:
    """One valid recording under an unrelated key: what a single live run leaves behind."""
    store = home / "cassettes"
    store.mkdir(parents=True)
    (store / "analyze.jsonl").write_bytes(Cassette("0" * 64, {"text": "{}", "model": "m"}).line())


def test_one_personal_recording_does_not_hide_the_committed_cassettes(tmp_path: Path) -> None:
    # The DEFAULT home (conftest points HOME at a temporary directory), so the previous code -- which
    # ignored VIGIL_HOME and always used ~/.vigil -- meets the same personal store this code does.
    home = Path.home() / ".vigil"
    _seed_personal_store(home)
    fx = load_fixture("fx03")
    wired = build_run(
        settings=load_settings({"VIGIL_HOME": str(home)}),
        trigger=Trigger(kind="eval", repo=fx.repo, pr=fx.pr, head_sha=fx.head_sha, mode="replay"),
        deps=ToolDeps(forge=FixtureForge(fx)),
        trace_path=tmp_path / "run.jsonl",
    )
    asyncio.run(wired.drive())
    state = wired.ctx.state
    assert "llm" not in list(state.degraded_caps), (
        f"replay missed the committed cassette: {state.degraded_caps} {state.reasons}"
    )
    assert any(str(f.source) == "llm" for f in state.findings), "the committed recording must be replayed"


def _key(digest: str) -> CassetteKey:
    return CassetteKey(purpose="analyze", model="m", rendered="", digest=digest)


def test_the_chain_is_per_key_first_hit_wins_and_a_total_miss_is_loud(tmp_path: Path) -> None:
    from vigil.llm.cassettes import ChainedCassettes

    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    (a / "analyze.jsonl").write_bytes(Cassette("1" * 64, {"text": "from-a"}).line())
    (b / "analyze.jsonl").write_bytes(
        Cassette("1" * 64, {"text": "from-b"}).line() + Cassette("2" * 64, {"text": "only-b"}).line()
    )
    chain = ChainedCassettes([CassetteStore(a), CassetteStore(b)])
    assert chain.lookup(_key("1" * 64))["text"] == "from-a", "the operator's recording wins where it exists"
    assert chain.lookup(_key("2" * 64))["text"] == "only-b", "and the committed one fills the gap"
    with pytest.raises(CassetteMiss):
        chain.lookup(_key("3" * 64))
    assert chain.recording is False and not hasattr(chain, "record"), "a replay chain can never write"
    assert chain.stats == {"hits": 2, "misses": 1, "recorded": 0}
