"""INIT must read `.vigil.toml` at the BASE sha, and the limits in it must actually bind.

Until 29 Nov the Trigger model had no `base_sha` field, so INIT's `if forge and base_sha` never held:
the file was never fetched, `config_loaded` recorded an empty source and digest, and every repository
ran on the built-in defaults whatever it had committed. The comment cap in the file (and the
operator's VIGIL_MAX_COMMENTS) were parsed, documented and ignored: the review was always capped at 25.

Each test drives the real pipeline on a fixture forge and asserts on what reached the FORGE.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path
from typing import Any

from vigil.config import load_settings
from vigil.forge.fake import Fixture, FixtureForge, load_fixture
from vigil.models import Trigger
from vigil.runs import build_run
from vigil.runtime import ToolDeps


def _two_finding_fixture(*, base_toml: str | None = None, head_toml: str | None = None) -> Fixture:
    """fx01 + fx04 in one pull request: two independent defects, two anchored comments."""
    a, b = load_fixture("fx01"), load_fixture("fx04")
    data = dict(a.data)
    data["diff"] = a.diff.rstrip("\n") + "\n" + b.diff
    data["files"] = {**a.files, **b.files}
    data["base_files"] = {**a.base_files, **b.base_files}
    if base_toml is not None:
        data["base_files"][".vigil.toml"] = base_toml
    if head_toml is not None:
        data["files"][".vigil.toml"] = head_toml
    return Fixture(data)


def _drive(
    fixture: Fixture, **settings_update: Any
) -> tuple[dict[str, Any], Any, FixtureForge, list[dict[str, Any]]]:
    forge = FixtureForge(fixture)
    settings = load_settings({})
    if settings_update:
        settings = settings.model_copy(update=settings_update)
    path = Path(tempfile.mkdtemp()) / "run.jsonl"
    wired = build_run(
        settings=settings,
        trigger=Trigger(
            kind="eval", repo=fixture.repo, pr=fixture.pr, head_sha=fixture.head_sha, mode="offline"
        ),
        deps=ToolDeps(forge=forge),
        trace_path=path,
    )
    summary = asyncio.run(wired.drive())
    events = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]
    return summary, wired.ctx.state, forge, events


def _staged_comments(forge: FixtureForge) -> int:
    assert len(forge.pending_reviews) == 1, forge.pending_reviews
    return len(forge.pending_reviews[0]["comments"])


def _config_loaded(events: list[dict[str, Any]]) -> dict[str, Any]:
    found = [e["data"] for e in events if e.get("kind") == "config_loaded"]
    assert len(found) == 1, found
    return found[0]


def test_baseline_two_defects_give_two_comments() -> None:
    """The control every other test is measured against."""
    summary, _, forge, events = _drive(_two_finding_fixture())
    assert summary["status"] == "done", summary
    assert _staged_comments(forge) == 2
    loaded = _config_loaded(events)
    assert loaded["source"] == forge.fixture.base_sha, "the config source must be the base sha, not empty"
    assert loaded["present"] is False and loaded["digest"], loaded


def test_the_base_branch_config_lowers_the_comment_cap() -> None:
    summary, state, forge, events = _drive(_two_finding_fixture(base_toml="[review]\nmax_comments = 1\n"))
    assert _staged_comments(forge) == 1, "review.max_comments = 1 at the base sha must bind"
    loaded = _config_loaded(events)
    assert loaded["present"] is True and loaded["sections"] == ["review"], loaded
    assert state.base_config["review"]["max_comments"] == 1
    assert (
        "get_file",
        {"repo": forge.fixture.repo, "sha": forge.fixture.base_sha, "path": ".vigil.toml"},
    ) in forge.calls
    assert any(r.startswith("unanchored:") for r in summary["reasons"]), (
        "the dropped comment must be accounted for"
    )


def test_the_pull_requests_own_config_is_never_read() -> None:
    """A PR that edits .vigil.toml must not review itself with the limits it wrote."""
    _, _, forge, events = _drive(_two_finding_fixture(head_toml="[review]\nmax_comments = 0\n"))
    assert _staged_comments(forge) == 2
    assert _config_loaded(events)["present"] is False
    assert not any(
        n == "get_file" and kw.get("sha") == forge.fixture.head_sha and kw.get("path") == ".vigil.toml"
        for n, kw in forge.calls
    )


def test_a_repository_cannot_raise_a_limit_above_the_operator() -> None:
    _, _, forge, events = _drive(
        _two_finding_fixture(base_toml="[budget]\nmax_comments = 500\n"), max_comments=1
    )
    assert _staged_comments(forge) == 1, "the operator's VIGIL_MAX_COMMENTS = 1 must win over the file's 500"
    assert "budget.max_comments: not_lower" in _config_loaded(events)["overrides_rejected"]


def test_the_operator_setting_binds_even_with_no_file() -> None:
    _, _, forge, _ = _drive(_two_finding_fixture(), max_comments=1)
    assert _staged_comments(forge) == 1


def test_zero_means_summary_only_not_the_default() -> None:
    """`or 25` in the policy turned a cap of 0 into 25."""
    _, _, forge, _ = _drive(_two_finding_fixture(base_toml="[review]\nmax_comments = 0\n"))
    assert _staged_comments(forge) == 0


def test_an_unreadable_config_fails_closed_and_the_run_continues() -> None:
    summary, state, forge, events = _drive(_two_finding_fixture(base_toml="[review\nmax_comments = = 1\n"))
    loaded = _config_loaded(events)
    assert loaded["fail_closed"] is True and loaded["overrides_rejected"][0].startswith("file: parse_error@")
    assert "config_invalid" in summary["reasons"], summary["reasons"]
    assert state.review_only is True
    assert summary["status"] in ("done", "degraded"), "a bad config file must not stop the review"
    assert _staged_comments(forge) == 2, "fail closed means the DEFAULTS, which allow both comments"


def test_policy_denies_a_staged_review_over_the_configured_cap() -> None:
    """Belt and braces: R-REVIEW-SIZE reads the same effective cap ACT composes with."""
    from vigil.policy.engine import _review_too_large

    class _Spec:
        name = "stage_review"

    class _Ctx:
        max_comments = 0

    assert _review_too_large(_Spec(), None, _Ctx(), {"comments": [{"path": "a", "line": 1}]}) is True
