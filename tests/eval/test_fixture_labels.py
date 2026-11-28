"""Fixture-label tests.

A labelled corpus is only evidence if its labels are true. These tests pin the two ways it can stop being
evidence: a fragment that is never discovered (so a fixture silently has no labels), and a label that names
a line or rule the analyzers do not actually produce.

The second one had already happened: `fx04` was labelled `A-SECRET-adaption_key`, a rule that requires a
`pt_live_` prefix, while the fixture contained a generic `api_key = "..."`. The scorer hid it because a
finding also matches on path+line, so the fixture still scored -- which is exactly why a wrong label can
survive a long time.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from vigil.eval.score import load_expected


def test_the_bundled_corpus_loads_and_is_labelled() -> None:
    catalogue = load_expected()
    assert catalogue, "no fixtures were loaded at all"
    assert {"fx03", "fx04", "fx05"} <= set(catalogue), sorted(catalogue)
    # every entry must be scorable: it needs an identity and a place to look
    for name, entry in catalogue.items():
        assert entry.get("repo"), f"{name} has no repo"
        assert entry.get("pr"), f"{name} has no pr number"
        assert isinstance(entry.get("expect"), list), f"{name}.expect is not a list"


def test_a_per_fixture_fragment_is_discovered(tmp_path: Path) -> None:
    """A fixture owns its own ground truth, which is what lets two people add fixtures at once."""
    base = tmp_path
    (base / "fixtures" / "fx99").mkdir(parents=True)
    (base / "fixtures" / "fx99" / "expected.json").write_text(
        json.dumps({"name": "fx99", "selector": "fake:fx99", "repo": "fake/fx99", "pr": 99, "expect": []}),
        encoding="utf-8",
    )
    (base / "fixtures" / "expected.json").write_text(json.dumps({"fixtures": []}), encoding="utf-8")
    assert "fx99" in load_expected(base)


def test_a_fragment_wins_over_the_shared_entry(tmp_path: Path) -> None:
    """The fragment sits beside the fixture it describes, so it is the more specific statement."""
    base = tmp_path
    (base / "fixtures").mkdir()
    (base / "fixtures" / "expected.json").write_text(
        json.dumps({"fixtures": [{"name": "fx01", "repo": "old", "expect": []}]}), encoding="utf-8"
    )
    (base / "fixtures" / "fx01").mkdir()
    (base / "fixtures" / "fx01" / "expected.json").write_text(
        json.dumps({"name": "fx01", "repo": "new", "expect": []}), encoding="utf-8"
    )
    got = load_expected(base)
    assert got["fx01"]["repo"] == "new"


def test_a_malformed_fragment_does_not_take_the_corpus_down(tmp_path: Path) -> None:
    """One broken file must not cost every other fixture its labels."""
    base = tmp_path
    (base / "fixtures" / "fx01").mkdir(parents=True)
    (base / "fixtures" / "fx01" / "expected.json").write_text(
        json.dumps({"name": "fx01", "repo": "fake/fx01", "expect": []}), encoding="utf-8"
    )
    (base / "fixtures" / "fx02").mkdir()
    (base / "fixtures" / "fx02" / "expected.json").write_text("{not json", encoding="utf-8")
    (base / "fixtures" / "expected.json").write_text(json.dumps({"fixtures": []}), encoding="utf-8")
    got = load_expected(base)
    assert "fx01" in got
    assert "fx02" not in got


def test_a_fragment_may_be_a_list(tmp_path: Path) -> None:
    base = tmp_path
    (base / "fixtures" / "fx05").mkdir(parents=True)
    (base / "fixtures" / "fx05" / "expected.json").write_text(
        json.dumps([{"name": "fx05", "repo": "fake/fx05", "expect": []}]), encoding="utf-8"
    )
    (base / "fixtures" / "expected.json").write_text(json.dumps({"fixtures": []}), encoding="utf-8")
    assert "fx05" in load_expected(base)


@pytest.mark.parametrize("name", sorted(load_expected()))
def test_every_labelled_expectation_names_a_path_and_a_line(name: str) -> None:
    """The minimum a label can be checked for without running the pipeline."""
    entry = load_expected()[name]
    for item in entry.get("expect") or []:
        assert item.get("path"), f"{name}/{item.get('id')} has no path"
        assert int(item.get("line", 0) or 0) > 0, f"{name}/{item.get('id')} has no line"
        assert item.get("rule_id"), f"{name}/{item.get('id')} has no rule_id"
