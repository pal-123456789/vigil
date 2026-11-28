"""Submission packet tests (MOD-19).

A checker that only accepts good packets proves nothing, so almost every test here hands
:func:`check_packet` a BROKEN packet: an empty directory, a zero-byte file, a phrase in the wrong
case, a revision that is not HEAD. The rules that matter are tested as rules rather than implied --
a missing file is a finding and never an exception, `must_contain` is case-sensitive and names the
phrase it missed, and no code path may read a real `.env`.

The evidence tests patch `subprocess.run` instead of creating a throwaway repository. `git init` plus a
synthetic commit needs a configured identity and leaves state behind, all to answer one question: what
does this module do with each answer git can give? The one thing patching cannot fake -- the real
repository -- is tested against the real repository at the bottom.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from vigil.demo import packet
from vigil.demo.packet import (
    EVIDENCE_VERDICT,
    REQUIREMENTS,
    Finding,
    PacketReport,
    Requirement,
    check_evidence_matches_head,
    check_packet,
)
from vigil.demo.verify_take import NOT_APPLICABLE

#: The repository this file ships in: tests/demo/test_packet.py -> the root two levels up.
ROOT = Path(__file__).resolve().parents[2]

#: The files the deliverable names as the minimum packet, independent of REQUIREMENTS.
DECLARED = (
    "README.md",
    "AGENT.md",
    "SAFETY.md",
    "EVAL.md",
    "NEARMISS.md",
    "docs/JUDGE.md",
    "LICENSE",
    ".env.example",
    ".agentware.toml",
    "Makefile",
    "pyproject.toml",
    "fixtures/expected.json",
    "evidence/VERDICT.txt",
)


def _content(requirement: Requirement) -> bytes:
    """A file that satisfies one requirement: its own phrases, padded past its byte floor."""
    phrases = "\n".join(requirement.must_contain) + "\n"
    return phrases.encode("utf-8") + b"#" * requirement.min_bytes


def _packet(root: Path) -> Path:
    """Materialise a packet that PASSES, so each test can break exactly one thing about it."""
    for requirement in REQUIREMENTS:
        path = root / requirement.path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(_content(requirement))
    return root


def _finding(report: PacketReport, path: str) -> Finding:
    """The one finding for ``path``. A report that omits a requirement would fail here, loudly."""
    return next(finding for finding in report.findings if finding.requirement == path)


def _verdict(root: Path, text: str) -> Path:
    path = root / EVIDENCE_VERDICT
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _git_says(monkeypatch: pytest.MonkeyPatch, stdout: str, returncode: int = 0) -> None:
    """Pin what git answers, without running it."""

    def run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr="")

    monkeypatch.setattr(packet.subprocess, "run", run)


# --------------------------------------------------------------------------- #
# the declaration itself
# --------------------------------------------------------------------------- #
def test_the_declared_packet_contains_every_required_file() -> None:
    declared = {requirement.path for requirement in REQUIREMENTS}
    assert set(DECLARED) <= declared, f"not declared: {sorted(set(DECLARED) - declared)}"


def test_every_requirement_says_why_a_judge_needs_it() -> None:
    """A failure is only actionable if the declaration says what the file is FOR."""
    for requirement in REQUIREMENTS:
        assert requirement.why.strip(), requirement.path
        assert requirement.min_bytes >= 1, requirement.path
        assert all(phrase for phrase in requirement.must_contain), requirement.path


def test_requirement_paths_are_unique_and_repo_relative() -> None:
    paths = [requirement.path for requirement in REQUIREMENTS]
    assert len(paths) == len(set(paths))
    for path in paths:
        assert not path.startswith("/"), path
        assert "\\" not in path, path
        assert not Path(path).is_absolute(), path
        assert ".." not in path.split("/"), path


def test_no_requirement_declares_a_real_env_file() -> None:
    """Reading a real `.env` would make this checker the leak. Only the example may be declared."""
    for requirement in REQUIREMENTS:
        if requirement.path.startswith(".env"):
            assert requirement.path == ".env.example", requirement.path


# --------------------------------------------------------------------------- #
# an incomplete packet is a report, not a crash
# --------------------------------------------------------------------------- #
def test_an_empty_directory_reports_every_requirement_as_missing(tmp_path: Path) -> None:
    report = check_packet(tmp_path)
    assert not report.ok
    assert len(report.findings) == len(REQUIREMENTS)
    assert report.failed == report.findings
    assert [finding.requirement for finding in report.findings] == [r.path for r in REQUIREMENTS]
    rendered = report.render()
    for finding in report.findings:
        assert not finding.ok, finding.requirement
        assert "missing" in finding.detail, finding.detail
        assert f"`{finding.requirement}`" in rendered, finding.requirement


def test_a_missing_file_is_a_finding_and_not_an_exception(tmp_path: Path) -> None:
    _packet(tmp_path)
    (tmp_path / "NEARMISS.md").unlink()
    report = check_packet(tmp_path)
    assert not report.ok
    assert len(report.failed) == 1
    assert "missing" in _finding(report, "NEARMISS.md").detail


def test_a_complete_packet_passes(tmp_path: Path) -> None:
    report = check_packet(_packet(tmp_path))
    assert report.ok
    assert report.failed == []
    assert "**Verdict: PASS**" in report.render()


def test_a_string_root_is_accepted(tmp_path: Path) -> None:
    assert check_packet(str(tmp_path)).as_dict() == check_packet(tmp_path).as_dict()


# --------------------------------------------------------------------------- #
# size
# --------------------------------------------------------------------------- #
def test_an_empty_file_fails_with_its_size(tmp_path: Path) -> None:
    _packet(tmp_path)
    (tmp_path / "README.md").write_bytes(b"")
    detail = _finding(check_packet(tmp_path), "README.md").detail
    assert "too small" in detail
    assert "0 bytes" in detail
    assert "2000" in detail


def test_a_whitespace_only_file_is_blank_rather_than_present(tmp_path: Path) -> None:
    """A placeholder created so the path exists is the shape this catches; it passes a byte floor."""
    _packet(tmp_path)
    (tmp_path / ".agentware.toml").write_bytes(b"\n" * 40)
    detail = _finding(check_packet(tmp_path), ".agentware.toml").detail
    assert "blank" in detail


def test_the_byte_floor_counts_bytes_rather_than_characters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(packet, "REQUIREMENTS", (Requirement("notes.md", "a floor test", min_bytes=30),))
    (tmp_path / "notes.md").write_text("é" * 20, encoding="utf-8")
    assert check_packet(tmp_path).ok


def test_a_requirement_with_no_phrases_still_needs_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(packet, "REQUIREMENTS", (Requirement("present.md", "exists at all"),))
    (tmp_path / "present.md").write_bytes(b"x")
    finding = check_packet(tmp_path).findings[0]
    assert finding.ok
    assert "not blank" in finding.detail


# --------------------------------------------------------------------------- #
# content
# --------------------------------------------------------------------------- #
def test_must_contain_is_case_sensitive_and_names_the_phrase_it_missed(tmp_path: Path) -> None:
    _packet(tmp_path)
    (tmp_path / "README.md").write_bytes(b"Vigil\nmake judge\nhonest limits\n" + b"#" * 3000)
    finding = _finding(check_packet(tmp_path), "README.md")
    assert not finding.ok
    assert "'Honest limits'" in finding.detail
    assert "make judge" not in finding.detail


def test_every_missing_phrase_is_named_not_just_the_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        packet,
        "REQUIREMENTS",
        (Requirement("notes.md", "two phrases", must_contain=("alpha", "beta")),),
    )
    (tmp_path / "notes.md").write_text("alpha\n", encoding="utf-8")
    detail = check_packet(tmp_path).findings[0].detail
    assert "'beta'" in detail
    assert "'alpha'" not in detail
    assert "case-sensitive literal" in detail


def test_a_pass_detail_says_what_was_verified(tmp_path: Path) -> None:
    """`ok=True` must still be informative: it is the evidence that the check really looked."""
    finding = _finding(check_packet(_packet(tmp_path)), "NEARMISS.md")
    assert finding.ok
    assert "Near Miss" in finding.detail
    assert "bytes" in finding.detail


def test_a_directory_where_a_file_is_expected_is_a_finding(tmp_path: Path) -> None:
    _packet(tmp_path)
    (tmp_path / "LICENSE").unlink()
    (tmp_path / "LICENSE").mkdir()
    finding = _finding(check_packet(tmp_path), "LICENSE")
    assert not finding.ok
    assert "unreadable" in finding.detail


# --------------------------------------------------------------------------- #
# the report
# --------------------------------------------------------------------------- #
def test_render_is_a_markdown_table_with_exactly_one_verdict_line(tmp_path: Path) -> None:
    report = check_packet(tmp_path)
    lines = report.render().splitlines()
    assert lines[0] == "# Submission packet"
    assert "|---|---|---|" in lines
    assert sum(1 for line in lines if "Verdict" in line) == 1


def test_the_verdict_counts_the_requirements_it_verified(tmp_path: Path) -> None:
    total = len(REQUIREMENTS)
    assert f"{total}/{total} requirements verified" in check_packet(_packet(tmp_path)).render()
    (tmp_path / "Makefile").unlink()
    failed = check_packet(tmp_path).render()
    assert f"{total - 1}/{total} requirements verified" in failed
    assert "**Verdict: FAIL**" in failed


def test_a_detail_containing_a_pipe_does_not_break_the_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The `why` text is printed inside a table cell, so a pipe in it must be escaped."""
    monkeypatch.setattr(packet, "REQUIREMENTS", (Requirement("gone.md", "a | pipe in the reason"),))
    row = next(line for line in check_packet(tmp_path).render().splitlines() if "`gone.md`" in line)
    assert "a \\| pipe" in row
    assert row.count("|") - row.count("\\|") == 4


def test_as_dict_is_json_safe_and_carries_the_same_verdict(tmp_path: Path) -> None:
    report = check_packet(tmp_path)
    data = report.as_dict()
    assert json.loads(json.dumps(data)) == data
    assert data["ok"] is False
    assert data["total"] == len(REQUIREMENTS)
    assert data["failed"] == data["total"]
    findings = data["findings"]
    assert isinstance(findings, list)
    assert {finding["requirement"] for finding in findings} == {r.path for r in REQUIREMENTS}


def test_as_dict_exposes_the_beats_that_do_not_apply_sorted(tmp_path: Path) -> None:
    beats = check_packet(tmp_path).as_dict()["not_applicable"]
    assert isinstance(beats, dict)
    assert beats == dict(sorted(NOT_APPLICABLE.items()))
    assert list(beats) == sorted(NOT_APPLICABLE)


def test_the_report_is_deterministic_and_names_no_absolute_path(tmp_path: Path) -> None:
    """Two roots, same contents: identical reports. A timestamp or a path would break this."""
    first_root = tmp_path / "one"
    second_root = tmp_path / "two"
    _packet(first_root)
    _packet(second_root)
    first = check_packet(first_root)
    second = check_packet(second_root)
    assert first.render() == second.render()
    assert first.as_dict() == second.as_dict()
    assert str(tmp_path) not in first.render()


def test_a_report_that_checked_nothing_is_not_a_pass() -> None:
    """The trap `TakeReport.keep` guards against: verifying nothing must not read as verified."""
    report = PacketReport(findings=[])
    assert not report.ok
    assert report.as_dict()["total"] == 0
    assert "**Verdict: FAIL**" in report.render()


def test_the_beats_that_do_not_apply_are_listed_with_their_reason(tmp_path: Path) -> None:
    """Silence about what this check does not check would read as covering everything."""
    rendered = check_packet(tmp_path).render()
    for beat, why in NOT_APPLICABLE.items():
        assert f"`{beat}`" in rendered, beat
        assert why in rendered, beat


def test_a_real_env_file_is_never_read(tmp_path: Path) -> None:
    """A canary in a real `.env`: any code path that opened it would print it."""
    canary = "CANARY-DO-NOT-PRINT-9f3a"
    (tmp_path / ".env").write_text(f"ADAPTION_API_KEY={canary}\n", encoding="utf-8")
    _packet(tmp_path)
    report = check_packet(tmp_path)
    assert canary not in report.render()
    assert canary not in json.dumps(report.as_dict())
    assert all(requirement.path != ".env" for requirement in REQUIREMENTS)


# --------------------------------------------------------------------------- #
# the evidence describes the code the judge has
# --------------------------------------------------------------------------- #
def test_evidence_naming_head_is_verified(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _verdict(tmp_path, "commit 77bc33f\nrun at 2026-11-28T13:41:28Z\npasses 19\nfailures 0\n")
    _git_says(monkeypatch, "77bc33f\n")
    finding = check_evidence_matches_head(tmp_path)
    assert finding.ok
    assert finding.requirement == EVIDENCE_VERDICT
    assert "77bc33f" in finding.detail


def test_evidence_from_another_commit_fails_and_names_both_hashes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real repository's shape: the evidence was produced at an earlier commit than HEAD."""
    _verdict(tmp_path, "commit ced18a4\nrun at 2026-11-28T13:41:28Z\npasses 19\nfailures 0\n")
    _git_says(monkeypatch, "77bc33f\n")
    finding = check_evidence_matches_head(tmp_path)
    assert not finding.ok
    assert "stale" in finding.detail
    assert "ced18a4" in finding.detail
    assert "77bc33f" in finding.detail


def test_a_short_hash_that_is_a_prefix_of_head_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`git rev-parse --short` lengthens an ambiguous abbreviation; a prefix is not staleness."""
    _verdict(tmp_path, "commit 77bc33f\npasses 19\nfailures 0\n")
    _git_says(monkeypatch, "77bc33f996e3\n")
    assert check_evidence_matches_head(tmp_path).ok


def test_a_verdict_naming_no_commit_is_a_finding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _verdict(tmp_path, "commit unknown\npasses 19\nfailures 0\n")
    _git_says(monkeypatch, "77bc33f\n")
    finding = check_evidence_matches_head(tmp_path)
    assert not finding.ok
    assert "no commit" in finding.detail


def test_a_missing_verdict_is_a_finding_and_not_an_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _git_says(monkeypatch, "77bc33f\n")
    finding = check_evidence_matches_head(tmp_path)
    assert not finding.ok
    assert "missing" in finding.detail


@pytest.mark.parametrize(("stdout", "returncode"), [("", 0), ("", 128)])
def test_git_that_cannot_answer_does_not_fail_the_packet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stdout: str, returncode: int
) -> None:
    """An unverifiable claim is not a false one: no revision must never be reported as staleness."""
    _verdict(tmp_path, "commit ced18a4\npasses 19\nfailures 0\n")
    _git_says(monkeypatch, stdout, returncode=returncode)
    finding = check_evidence_matches_head(tmp_path)
    assert finding.ok
    assert "not checked" in finding.detail
    assert "ced18a4" in finding.detail


def test_git_missing_entirely_does_not_fail_the_packet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _verdict(tmp_path, "commit ced18a4\npasses 19\nfailures 0\n")
    monkeypatch.setattr(packet.shutil, "which", lambda name: None)
    finding = check_evidence_matches_head(tmp_path)
    assert finding.ok
    assert "git is not installed here" in finding.detail


def test_a_directory_that_is_not_a_repository_does_not_fail_the_packet(tmp_path: Path) -> None:
    """Real git, no repository -- the state a judge's unpacked tarball would be in."""
    _verdict(tmp_path, "commit ced18a4\npasses 19\nfailures 0\n")
    finding = check_evidence_matches_head(tmp_path)
    assert finding.ok
    assert "ced18a4" in finding.detail


def test_the_real_repository_is_checked_without_raising() -> None:
    """The integration that matters: the checker runs against the repository it ships in."""
    finding = check_evidence_matches_head(ROOT)
    assert finding.requirement == EVIDENCE_VERDICT
    assert finding.detail
    verdict = ROOT / EVIDENCE_VERDICT
    if not verdict.exists():
        pytest.skip(f"make judge is regenerating {EVIDENCE_VERDICT}")
    named = packet.COMMIT_RE.search(verdict.read_text(encoding="utf-8"))
    assert named is not None, "the real evidence must name a commit"
    assert named.group(1).lower() in finding.detail


def test_the_real_packet_passes() -> None:
    """The calibration test: the checker has to pass on the repository it ships in.

    A requirement the real repository does not meet is a finding to report, not to weaken. The one
    exception is a live judge run: `scripts/judge.sh` starts with `rm -rf evidence/` and rewrites the
    verdict about forty seconds later, so during that window the evidence file is legitimately
    absent. That transient case is skipped rather than asserted -- the missing-file rule itself is
    pinned by `test_an_empty_directory_reports_every_requirement_as_missing`.
    """
    if not (ROOT / EVIDENCE_VERDICT).exists():
        pytest.skip("make judge is regenerating evidence/ right now; re-run once it has finished")
    report = check_packet(ROOT)
    assert report.ok, report.render()
