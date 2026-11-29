"""`.vigil.toml` sections that now BIND, each proven through a real run (README "honest limits").

Until 29 Nov only the comment cap was consumed; the other sections were parsed, clamped, recorded and
ignored. GATHER's size caps were two constants, so even the operator's VIGIL_MAX_FILES /
VIGIL_MAX_CHANGED_LINES were ignored. Each test puts a file at the BASE sha (never the PR's own copy)
and asserts on what the run did.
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


def _fixture(base_toml: str | None = None, name: str = "fx01") -> Fixture:
    fx = load_fixture(name)
    data = dict(fx.data)
    data["base_files"] = dict(fx.base_files)
    if base_toml is not None:
        data["base_files"][".vigil.toml"] = base_toml
    return Fixture(data)


def _run(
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
    return summary, wired, forge, events


def _event(events: list[dict[str, Any]], kind: str) -> dict[str, Any]:
    return next(e["data"] for e in events if e["kind"] == kind)


def test_baseline_fx01_is_reviewed() -> None:
    summary, wired, forge, _ = _run(_fixture())
    assert summary["status"] == "done" and len(wired.ctx.state.findings) == 1 and forge.submitted


def test_triggers_size_cap_in_the_file_escalates_an_oversized_pr() -> None:
    summary, _, forge, _ = _run(_fixture("[triggers]\nmax_changed_lines = 1\n"))
    assert summary["status"] == "needs_human", summary
    assert forge.submitted == [], "an over-cap PR is escalated, never half-reviewed"


def test_the_operator_size_setting_binds_too() -> None:
    summary, _, _, _ = _run(_fixture(), max_files=0)
    assert summary["status"] == "needs_human"


def test_paths_ignore_skips_matching_files_and_says_so() -> None:
    summary, wired, _, events = _run(_fixture('[paths]\nignore = ["**/diagnostics.py"]\n'))
    assert wired.ctx.state.findings == [], "an ignored file must not be analysed"
    assert _event(events, "gather")["ignored"] == ["src/app/diagnostics.py"]
    assert summary["status"] in ("done", "degraded")


def test_paths_ignore_glob_matches_at_the_repository_root() -> None:
    from vigil.phases.gather import path_ignored

    assert path_ignored("vendor/lib.py", ["**/vendor/**"])
    assert path_ignored("a/b/vendor/x.js", ["**/vendor/**"])
    assert path_ignored("package.lock", ["**/*.lock"])
    assert not path_ignored("src/vendors.py", ["**/vendor/**"])


def test_budget_section_lowers_a_cap_before_any_spend() -> None:
    summary, wired, _, events = _run(_fixture("[budget]\nmax_tool_calls = 2\n"))
    assert wired.budget.limits.max_tool_calls == 2
    assert _event(events, "config_loaded")["budget_tightened"] == ["max_tool_calls"]
    assert summary["status"] != "done", "two tool calls cannot complete a review: the cap must bind"


def test_budget_section_can_never_raise_a_cap() -> None:
    _, wired, _, events = _run(_fixture("[budget]\nmax_tool_calls = 100000\n"))
    assert wired.budget.limits.max_tool_calls == load_settings({}).max_tool_calls
    assert _event(events, "config_loaded")["budget_tightened"] == []


def test_min_severity_inline_keeps_lower_findings_out_of_inline_comments_but_in_the_summary() -> None:
    _, wired, forge, _ = _run(_fixture('[review]\nmin_severity_inline = "critical"\n'))
    severities = {f.severity for f in wired.ctx.state.findings}
    pending = forge.pending_reviews[0]
    if "critical" not in severities:
        assert pending["comments"] == [], "nothing below the floor may be posted inline"
    assert all(f.title[:30] in pending["body"] for f in wired.ctx.state.findings), (
        "the summary still names it"
    )


def test_max_comments_per_file_moves_the_excess_to_the_summary() -> None:
    from vigil.review.compose import build_review

    _, wired, _, _ = _run(_fixture())
    base = wired.ctx.state.findings[0]
    findings = [base.model_copy(update={"id": f"f_00000000000{i}", "line": base.line}) for i in range(3)]

    class _Index:
        def can_comment(self, path: str, line: int, side: str) -> bool:
            return True

    draft, unanchored = build_review(findings, _Index(), wired.ctx.state.pr, max_comments_per_file=1)
    assert len(draft.comments) == 1 and len(unanchored) == 2
