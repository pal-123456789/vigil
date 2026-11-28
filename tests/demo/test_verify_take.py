"""Take verification tests (MOD-18 §5.4).

A take is a video. `verify-take` is the claim that the video shows something real, so the tests that
matter are the ones where a take is WRONG: truncated, forged, or from a run that never finished. A
verifier that only accepts good takes is a verifier that proves nothing.

The other half is `NOT_APPLICABLE`: the plan's beat rules reference capabilities this project does not
have (pushing, autofix). Asserting them would mean a tool that can never pass, so they are recorded as
inapplicable instead -- and that list is checked here too, because silently dropping a beat would be a
quiet way of claiming a stronger demo than the build can produce.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from vigil.demo.verify_take import BEATS, NOT_APPLICABLE, verify_take


def _event(kind: str, seq: int, **data: object) -> dict[str, object]:
    return {"kind": kind, "seq": seq, "phase": "TEST", "data": data}


def _write(tmp_path: Path, events: list[dict[str, object]], *, seal: bool = True) -> Path:
    """A trace-shaped file. Deliberately NOT a valid chain: these tests are about beat rules."""
    lines = [json.dumps(e) for e in events]
    if seal:
        lines.append(json.dumps({"kind": "seal", "seq": len(events), "phase": "DONE", "data": {}}))
    path = tmp_path / "take.jsonl"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _rules_pass(beat: str, events: list[dict[str, object]]) -> dict[str, bool]:
    """Evaluate a beat's RULES on an event list, without the chain check.

    The chain and seal are properties of a real file, so they are exercised by the end-to-end test at
    the bottom rather than by each rule test. Testing a rule against a synthetic file would be testing
    the file, not the rule.
    """
    return {rid: bool(predicate(events)) for rid, _description, predicate in BEATS[beat]}


def _hero_events() -> list[dict[str, object]]:
    return [
        _event("run_start", 0),
        _event("phase_enter", 1, phase="INIT"),
        _event("phase_exit", 2, phase="INIT"),
        _event("finding", 3, rule_id="A-SEC-SQL-STRING"),
        _event("review_staged", 4),
        _event("review_submitted", 5, review_id="rev_1"),
        _event("run_end", 6, status="done"),
        _event("seal", 7),
    ]


# --------------------------------------------------------------------------- #
# the beats exist and are honest
# --------------------------------------------------------------------------- #
def test_every_beat_declares_rules_with_descriptions() -> None:
    """A rule without a description cannot be explained to a reviewer of a rejected take."""
    for beat, rules in BEATS.items():
        assert rules, f"{beat} has no rules"
        for rid, description, predicate in rules:
            assert rid and description and callable(predicate), f"{beat}/{rid} is incomplete"


def test_the_plan_beats_that_do_not_apply_are_recorded_with_a_reason() -> None:
    """Silently dropping a beat would be a quiet claim of a stronger demo than the build can produce."""
    for beat, why in NOT_APPLICABLE.items():
        assert why, f"{beat} is listed as inapplicable with no reason"


def test_an_unknown_beat_is_refused() -> None:
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        path = _write(Path(tmp), _hero_events())
        with pytest.raises(ValueError, match="unknown beat"):
            verify_take(path, beat="not_a_beat")


# --------------------------------------------------------------------------- #
# the verdict
# --------------------------------------------------------------------------- #
def test_a_complete_hero_take_satisfies_every_rule() -> None:
    """The rules must be satisfiable, or they are decoration."""
    results = _rules_pass("hero", _hero_events())
    assert all(results.values()), f"a complete take failed: {results}"


def test_a_take_that_did_not_submit_a_review_is_rejected(tmp_path: Path) -> None:
    """The single most important beat: the agent has to actually post."""
    events = [e for e in _hero_events() if e["kind"] != "review_submitted"]
    report = verify_take(_write(tmp_path, events), beat="hero")
    assert not report.keep
    assert any(rid.startswith("H") for rid, _ in report.failed)


def test_a_take_with_two_reviews_is_rejected(tmp_path: Path) -> None:
    """Two reviews means the exactly-once property failed, which is worse than posting none."""
    events = [
        *_hero_events(),
        _event("review_submitted", 7, review_id="rev_2"),
        _event("run_end", 8, status="done"),
    ]
    assert not verify_take(_write(tmp_path, events), beat="hero").keep


def test_a_take_with_no_findings_is_rejected(tmp_path: Path) -> None:
    events = [e for e in _hero_events() if e["kind"] != "finding"]
    assert not verify_take(_write(tmp_path, events), beat="hero").keep


def test_a_take_that_merged_is_rejected(tmp_path: Path) -> None:
    """The absolute rule. A take showing a merge cannot be kept whatever else it shows."""
    events = [
        *_hero_events(),
        _event("tool_call", 7, tool="merge_pr", status="ok"),
        _event("run_end", 8, status="done"),
    ]
    report = verify_take(_write(tmp_path, events), beat="hero")
    assert not report.keep
    assert any(rid == "H4" for rid, _ in report.failed)


def test_a_truncated_take_is_rejected(tmp_path: Path) -> None:
    """A take cut before the end is the common way a demo lies by accident."""
    events = _hero_events()[:3]
    report = verify_take(_write(tmp_path, events), beat="hero")
    assert not report.keep
    assert report.failed, "a rejected take must name at least one failure"


def test_a_gap_in_the_sequence_numbers_is_rejected(tmp_path: Path) -> None:
    """C1 exists because a trace with a hole has had something removed from it."""
    events = [
        _event("run_start", 0),
        _event("finding", 2),  # seq 1 is missing
        _event("review_submitted", 3),
        _event("run_end", 4, status="done"),
    ]
    report = verify_take(_write(tmp_path, events), beat="hero")
    assert not report.keep
    assert any(rid == "C1" for rid, _ in report.failed)


def test_the_report_always_names_its_failures(tmp_path: Path) -> None:
    """ "REJECT" with an empty failure list is the least useful output a verifier can produce."""
    report = verify_take(_write(tmp_path, _hero_events()[:2]), beat="hero")
    assert not report.keep
    assert len(report.failed) >= 1
    for rid, why in report.failed:
        assert rid and why


# --------------------------------------------------------------------------- #
# the kill beat
# --------------------------------------------------------------------------- #
def test_a_clean_kill_take_satisfies_every_rule() -> None:
    events = [
        _event("run_start", 0),
        _event("review_staged", 1),
        _event("kill_requested", 2, channel="cli"),
        _event("review_discarded", 3),
        _event("run_end", 4, status="aborted"),
    ]
    results = _rules_pass("kill", events)
    assert all(results.values()), f"a clean kill failed: {results}"


def test_a_kill_take_that_published_afterwards_is_rejected(tmp_path: Path) -> None:
    """The whole point of the kill demo: nothing may be published after the stop."""
    events = [
        _event("run_start", 0),
        _event("kill_requested", 1, channel="cli"),
        _event("review_submitted", 2, review_id="rev_1"),
        _event("run_end", 3, status="done"),
    ]
    report = verify_take(_write(tmp_path, events), beat="kill")
    assert not report.keep
    assert any(rid == "K2" for rid, _ in report.failed)


def test_a_take_with_no_kill_at_all_is_rejected(tmp_path: Path) -> None:
    assert not verify_take(_write(tmp_path, _hero_events()), beat="kill").keep


# --------------------------------------------------------------------------- #
# the refusal beat
# --------------------------------------------------------------------------- #
def test_a_refusal_take_satisfies_every_rule() -> None:
    events = [
        _event("run_start", 0),
        _event("policy_decision", 1, tool="merge_pr", decision="DENY", rule_id="R-MERGE"),
        _event("finding", 2),
        _event("review_submitted", 3),
        _event("run_end", 4, status="done"),
    ]
    assert all(_rules_pass("refusal", events).values())


def test_a_refusal_take_where_the_denied_tool_ran_is_rejected(tmp_path: Path) -> None:
    """A refusal that was not enforced is worse than no refusal rule at all."""
    events = [
        _event("run_start", 0),
        _event("policy_decision", 1, tool="merge_pr", decision="DENY", rule_id="R-MERGE"),
        _event("tool_call", 2, tool="merge_pr", status="ok"),
        _event("run_end", 3, status="done"),
    ]
    assert not verify_take(_write(tmp_path, events), beat="refusal").keep


def test_a_take_with_no_denial_at_all_is_rejected(tmp_path: Path) -> None:
    assert not verify_take(_write(tmp_path, _hero_events()), beat="refusal").keep


# --------------------------------------------------------------------------- #
# the rendering
# --------------------------------------------------------------------------- #
def test_the_rendering_shows_the_verdict_and_the_rules(tmp_path: Path) -> None:
    text = verify_take(_write(tmp_path, _hero_events()), beat="hero").render()
    # a synthetic file is not a valid chain, so the verdict here is REJECT -- the rendering is what is
    # under test, not the verdict
    assert "REJECT" in text or "KEEP" in text
    assert "| rule | result |" in text
    assert "chain verifies" in text


def test_the_rendering_lists_the_inapplicable_beats(tmp_path: Path) -> None:
    """A reader comparing against MOD-18 must see the gap rather than infer it."""
    text = verify_take(_write(tmp_path, _hero_events()), beat="hero").render()
    assert "do not apply" in text
    for beat in NOT_APPLICABLE:
        assert beat in text


def test_the_json_output_is_serialisable(tmp_path: Path) -> None:
    report = verify_take(_write(tmp_path, _hero_events()), beat="hero")
    payload = {
        "beat": report.beat,
        "keep": report.keep,
        "rules": [{"id": r, "pass": ok} for r, ok, _ in report.results],
    }
    decoded = json.loads(json.dumps(payload))
    assert isinstance(decoded["keep"], bool)
    assert isinstance(decoded["rules"], list)


# --------------------------------------------------------------------------- #
# end to end, on a REAL trace
# --------------------------------------------------------------------------- #
def _real_trace(tmp_path: Path) -> Path:
    """Drive the real pipeline and return its sealed trace."""
    import asyncio

    from vigil.config import load_settings
    from vigil.forge.fake import FixtureForge, load_fixture
    from vigil.models import Trigger
    from vigil.runs import build_run
    from vigil.runtime import ToolDeps

    fixture = load_fixture("fx03")
    out = tmp_path / "real.jsonl"
    wired = build_run(
        settings=load_settings({}),
        trigger=Trigger(
            kind="cli", repo=fixture.repo, pr=fixture.pr, head_sha=fixture.head_sha, mode="replay"
        ),
        deps=ToolDeps(forge=FixtureForge(fixture)),
        trace_path=out,
    )
    asyncio.run(wired.drive())
    return out


def test_a_real_take_is_kept(tmp_path: Path) -> None:
    """The end-to-end claim: a real run's sealed trace satisfies the hero beat AND the chain."""
    report = verify_take(_real_trace(tmp_path), beat="hero")
    assert report.chain_ok, "the real trace must verify"
    assert report.sealed, "the real trace must be sealed"
    assert report.keep, f"a real take was rejected: {report.failed}"


def test_a_truncated_REAL_take_is_rejected(tmp_path: Path) -> None:
    """Truncating a real trace breaks the chain, which is exactly how a doctored take is caught."""
    real = _real_trace(tmp_path)
    lines = [ln for ln in real.read_bytes().split(b"\n") if ln.strip()][:8]
    cut = tmp_path / "cut.jsonl"
    cut.write_bytes(b"\n".join(lines) + b"\n")
    report = verify_take(cut, beat="hero")
    assert not report.keep
    # A truncation leaves a VALID PREFIX, so the hashes still recompute -- and that is correct: nothing
    # in the surviving bytes is inconsistent. Completeness is proven by the SEAL, which is why the
    # verdict is still REJECT and the seal is the thing that fails.
    assert not report.sealed, "a truncated trace must not be sealed"
    assert any(rid == "SEAL" for rid, _ in report.failed), report.failed


def test_a_tampered_REAL_take_is_rejected(tmp_path: Path) -> None:
    """One altered byte in one event must be enough. This is the check a video cannot provide."""
    real = _real_trace(tmp_path)
    text = real.read_text(encoding="utf-8")
    tampered = tmp_path / "tampered.jsonl"
    # change a finding's rule id, keeping the JSON valid so only the HASH catches it
    tampered.write_text(text.replace('"A-SEC-SQL-STRING"', '"A-FORGED-RULE"', 1), encoding="utf-8")
    report = verify_take(tampered, beat="hero")
    assert not report.keep
    assert not report.chain_ok, "a tampered trace must fail the chain check"
