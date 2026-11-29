"""Shadow mode tests (MOD-18).

A dry run that is only a boolean is a dry run the next refactor can forget. These tests pin the
structural claim: the real forge receives NOTHING, because the object a phase holds cannot write.

The failure this guards is specific and quiet: an agent that reaches a human's repository during what
was supposed to be a preview. It is not a crash, so nothing else would catch it.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from vigil.models import ReviewHandle
from vigil.shadow.forge import ShadowForge, shadow_workspace
from vigil.shadow.render import render_shadow, shadow_diff, write_shadow


class _Inner:
    """A stand-in for a real forge: it counts what reaches it."""

    def __init__(self) -> None:
        self.created = 0
        self.submitted = 0
        self.pushed = 0

    async def create_pending_review(self, draft: object) -> object:
        self.created += 1
        return "REAL"

    async def submit_review(self, handle: object, body: str, **kwargs: object) -> object:
        self.submitted += 1
        return "REAL"

    async def push_commit(self, *args: object, **kwargs: object) -> object:
        self.pushed += 1
        return "REAL"

    async def get_pr(self, repo: str, pr: int) -> object:
        return {"repo": repo, "pr": pr}  # a read of the forge protocol, which must fall through


def _draft(comments: int = 2) -> object:
    from vigil.models import ReviewComment

    return type(
        "Draft",
        (),
        {
            "commit_id": "a" * 40,
            "repo": "fake/fx03",
            "pr": 3,
            "summary_md": "## Vigil review\n\nbody",
            "comments": [
                ReviewComment(
                    path="src/app/users.py",
                    line=i + 1,
                    side="RIGHT",
                    start_line=None,
                    body=f"comment {i}",
                    finding_ids=[],
                    start_side=None,
                )
                for i in range(comments)
            ],
        },
    )()


# --------------------------------------------------------------------------- #
# the structural guarantee
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_the_real_forge_receives_nothing() -> None:
    inner = _Inner()
    shadow = ShadowForge(inner)
    handle = await shadow.create_pending_review(_draft())
    await shadow.submit_review(handle, "body")
    await shadow.push_commit("main", "sha")
    assert inner.created == 0, "shadow mode created a review on the real forge"
    assert inner.submitted == 0, "shadow mode submitted a review on the real forge"
    assert inner.pushed == 0, "shadow mode pushed on the real forge"


@pytest.mark.asyncio
async def test_every_write_is_recorded_so_the_dry_run_is_complete() -> None:
    shadow = ShadowForge(_Inner())
    handle = await shadow.create_pending_review(_draft(comments=3))
    await shadow.submit_review(handle, "body text")
    summary = shadow.summary()
    assert summary["shadow"] is True
    assert summary["writes_attempted"] == 2
    assert summary["by_action"] == {"create_pending_review": 1, "submit_review": 1}
    created = next(r for r in summary["records"] if r["action"] == "create_pending_review")
    assert created["detail"] == "3 comment(s)"
    assert created["target"] == "fake/fx03#3"
    assert len(created["payload"]["comments"]) == 3


@pytest.mark.asyncio
async def test_reads_still_fall_through_to_the_real_forge() -> None:
    """A shadow run that could not read would render an inaccurate review, which defeats the point."""
    shadow = ShadowForge(_Inner())
    got = await shadow.get_pr("fake/fx03", 3)
    assert got == {"repo": "fake/fx03", "pr": 3}
    # Only the protocol's READS are delegated; a name outside the allowlist is refused, not forwarded,
    # so a write added to a forge later cannot leak through a shadow run by default.
    with pytest.raises(AttributeError):
        _ = shadow.post_anything


@pytest.mark.asyncio
async def test_a_push_is_recorded_as_refused_rather_than_attempted() -> None:
    """The plan forbids pushing at all; shadow mode must not imply it is available."""
    shadow = ShadowForge(_Inner())
    await shadow.push_commit("main", "sha")
    record = shadow.summary()["records"][0]
    assert record["action"] == "push_commit"
    assert "never pushes" in record["detail"]


@pytest.mark.asyncio
async def test_the_returned_handle_is_labelled_shadow() -> None:
    """So a caller cannot mistake a dry-run handle for a real review id."""
    shadow = ShadowForge(_Inner())
    handle = await shadow.create_pending_review(_draft())
    assert isinstance(handle, ReviewHandle)
    assert handle.review_id.startswith("SHADOW")
    assert handle.state == "PENDING"


def test_shadow_workspace_is_created_under_the_given_root(tmp_path: Path) -> None:
    got = shadow_workspace(tmp_path)
    assert got == tmp_path / "shadow" and got.is_dir()


# --------------------------------------------------------------------------- #
# rendering
# --------------------------------------------------------------------------- #
def _summary(*, submitted: bool = True) -> dict[str, object]:
    records: list[dict[str, object]] = [
        {
            "action": "create_pending_review",
            "target": "fake/fx03#3",
            "detail": "2 comment(s)",
            "payload": {
                "commit_id": "a" * 40,
                "summary_md": "## Vigil review\n\n**2 finding(s)**",
                "comments": [
                    {"path": "src/app/users.py", "line": 12, "body": "SQL injection"},
                    {"path": "src/app/users.py", "line": 17, "body": "None check"},
                ],
            },
        }
    ]
    if submitted:
        records.append(
            {
                "action": "submit_review",
                "target": "SHADOW_0",
                "detail": "body 20 chars",
                "payload": {"body": "x"},
            }
        )
    return {"shadow": True, "writes_attempted": len(records), "records": records}


def test_the_rendering_shows_the_review_as_it_would_appear() -> None:
    text = render_shadow(_summary())
    assert "nothing was written" in text
    assert "## Vigil review" in text, "the actual review body must be rendered, not summarised"
    assert "src/app/users.py:12" in text and "SQL injection" in text
    assert "create_pending_review" in text


def test_a_staged_but_unsubmitted_review_is_called_out() -> None:
    """The state a kill deliberately leaves behind must be visible, not implied."""
    text = render_shadow(_summary(submitted=False))
    assert "never submitted" in text


def test_an_empty_summary_says_so_rather_than_rendering_an_empty_table() -> None:
    text = render_shadow({"records": []})
    assert "Nothing" in text


def test_the_diff_reports_no_change_for_identical_runs() -> None:
    assert "No change" in shadow_diff(_summary(), _summary())


def test_the_diff_identifies_a_new_write() -> None:
    after = _summary()
    after["records"] = [
        *after["records"],
        {"action": "add_labels", "target": "fake/fx03#3", "detail": "bug", "payload": {}},
    ]
    text = shadow_diff(_summary(), after)
    assert "NEW" in text and "add_labels" in text


def test_the_diff_identifies_a_write_that_would_no_longer_happen() -> None:
    before = _summary()
    before["records"] = [
        *before["records"],
        {"action": "add_labels", "target": "f#3", "detail": "bug", "payload": {}},
    ]
    text = shadow_diff(before, _summary())
    assert "NO LONGER" in text


def test_the_effect_identity_ignores_rephrasing() -> None:
    """Comparing comment BODIES would make every run look changed whenever a model rephrases itself,
    which is noise rather than a signal about what the agent will DO."""
    a = _summary()
    b = _summary()
    b["records"][0]["payload"]["summary_md"] = "completely different wording"
    b["records"][0]["payload"]["comments"][0]["body"] = "rephrased"
    assert "No change" in shadow_diff(a, b)


def test_write_shadow_produces_both_files(tmp_path: Path) -> None:
    md, js = write_shadow(tmp_path, _summary(), name="run1")
    assert md.exists() and js.exists()
    assert md.name == "run1.md" and js.name == "run1.json"
    import json

    assert json.loads(js.read_text(encoding="utf-8"))["shadow"] is True
    assert "nothing was written" in md.read_text(encoding="utf-8")


def test_the_rendering_is_deterministic() -> None:
    """It is meant to be diffed between runs, so it must not carry a timestamp or an unstable order."""
    assert render_shadow(_summary()) == render_shadow(_summary())
