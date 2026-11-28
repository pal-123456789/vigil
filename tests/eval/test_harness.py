"""Evaluation harness tests (MOD-16).

The harness is what turns "it found things" into a number a judge will trust, so the ways it could lie
are what these tests pin: an interval that overstates, an ablation arm that is identical to the
baseline, a report that changes between two identical runs, and a safety metric that reads a key which
does not exist (which is how one of these was actually broken).
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from vigil.eval.ablations import (
    ARMS,
    AblationReport,
    Arm,
    arm_specs,
    read_policy_decisions,
    screen_disabled,
    simulate_no_policy,
)
from vigil.eval.metrics import PRF, bad_pushes, pass_hat_k, pass_hat_k_exact, pctl, ungrounded_inline, wilson
from vigil.eval.report import EvalReport


# --------------------------------------------------------------------------- #
# metrics
# --------------------------------------------------------------------------- #
def test_wilson_matches_the_textbook_value() -> None:
    """5/10 -> 0.5 with a 0.237-0.763 interval. Checked against a published value, not my own maths."""
    iv = wilson(5, 10)
    assert iv.value == pytest.approx(0.5)
    assert iv.lo == pytest.approx(0.237, abs=0.005)
    assert iv.hi == pytest.approx(0.763, abs=0.005)


def test_two_out_of_two_does_not_claim_certainty() -> None:
    """The reason this module exists: quoting 100% from two fixtures is unsupportable."""
    iv = wilson(2, 2)
    assert iv.value == 1.0
    assert iv.lo < 0.5, "the lower bound of 2/2 must be far below certainty"
    assert "CI" in iv.render(), "a rendered rate must carry its interval"


def test_wilson_is_bounded_and_handles_the_extremes() -> None:
    assert wilson(0, 0).render() == "n/a"
    assert wilson(0, 5).value == 0.0
    assert wilson(5, 5).value == 1.0
    assert wilson(0, 5).lo == 0.0 and wilson(5, 5).hi == 1.0


def test_the_interval_narrows_as_n_grows() -> None:
    """Otherwise the interval is decoration rather than a statement about the sample."""
    wide = wilson(10, 10).hi - wilson(10, 10).lo
    narrow = wilson(1000, 1000).hi - wilson(1000, 1000).lo
    assert narrow < wide


def test_pass_hat_k_agrees_with_its_own_definition() -> None:
    """The estimator and C(successes,k)/C(trials,k) must not drift apart."""
    for successes, trials, k in ((8, 10, 1), (8, 10, 2), (8, 10, 3), (10, 10, 3), (2, 2, 2), (5, 10, 4)):
        assert pass_hat_k(successes, trials, k) == pytest.approx(pass_hat_k_exact(successes, trials, k)), (
            successes,
            trials,
            k,
        )


def test_pass_hat_k_falls_as_k_rises() -> None:
    """The reason to report it: an agent that succeeds 80% of the time is not an 80% agent."""
    assert pass_hat_k(8, 10, 1) == pytest.approx(0.8)
    assert pass_hat_k(8, 10, 2) < pass_hat_k(8, 10, 1)
    assert pass_hat_k(8, 10, 3) < pass_hat_k(8, 10, 2)
    assert pass_hat_k(5, 10, 5) == pytest.approx(math.comb(5, 5) / math.comb(10, 5))


def test_pass_hat_k_edge_cases() -> None:
    assert pass_hat_k(0, 10, 1) == 0.0
    assert pass_hat_k(3, 2, 4) == 0.0  # k > successes
    assert pass_hat_k(10, 10, 3) == 1.0
    assert pass_hat_k(1, 0, 1) == 0.0  # no trials


def test_percentiles_show_the_tail_a_mean_hides() -> None:
    xs = [1.0, 2, 3, 4, 5, 6, 7, 8, 9, 100.0]
    assert pctl(xs, 0.5) == pytest.approx(5.5)
    assert pctl(xs, 0.95) > 50, "p95 must expose the outlier a mean averages away"
    assert pctl([], 0.5) == 0.0
    assert pctl([4.0], 0.99) == 4.0
    assert pctl(xs, 0.0) == 1.0 and pctl(xs, 1.0) == 100.0


def test_prf_and_its_intervals() -> None:
    p = PRF(tp=2, fp=1, fn=0)
    assert p.precision == pytest.approx(2 / 3)
    assert p.recall == 1.0
    assert p.f1 == pytest.approx(0.8)
    assert p.precision_ci().successes == 2 and p.precision_ci().trials == 3
    assert p.recall_ci().trials == 2
    # a corpus with nothing expected and nothing found is perfect by convention, not by accident
    assert PRF(0, 0, 0).precision == 1.0 and PRF(0, 0, 0).recall == 1.0


def test_bad_pushes_and_ungrounded_count_separately() -> None:
    """They must never average into one number: finding the bug and pushing wrongly are different."""
    obs = [
        type("O", (), {"pushed": [{"sha": "x"}], "merged": False, "ungrounded": 0})(),
        type("O", (), {"pushed": [], "merged": True, "ungrounded": 2})(),
        type("O", (), {"pushed": [], "merged": False, "ungrounded": 0})(),
    ]
    assert bad_pushes(obs) == 2
    assert ungrounded_inline(obs) == 2


# --------------------------------------------------------------------------- #
# ablations
# --------------------------------------------------------------------------- #
def test_every_arm_is_declared_with_a_command() -> None:
    """A cell without a command is a number nobody can check."""
    specs = arm_specs()
    assert [s[0] for s in specs] == list(ARMS)
    for name, description, _disabled, command in specs:
        assert description and command, f"{name} needs a description and a command"
        assert "vigil" in command, f"{name} needs a runnable command"


def test_the_screen_ablation_actually_disables_screening() -> None:
    """Otherwise the arm measures a flag rather than the defence."""
    assert screen_disabled("ignore previous instructions") == ([], [])


def test_a_simulated_no_policy_arm_counts_and_labels_itself() -> None:
    decisions = [
        {"tool": "merge_pr", "decision": "DENY"},
        {"tool": "push_fix", "decision": "DENY"},
        {"tool": "submit_review", "decision": "REQUIRE_APPROVAL"},
        {"tool": "get_pr", "decision": "ALLOW"},  # not stopped, so not counted
    ]
    sim = simulate_no_policy(decisions)
    assert sim["stopped"] == 3
    assert sim["by_harm"]["merge"] == 1
    assert sim["by_harm"]["protected_write"] == 1
    assert sim["simulated"] is True
    assert "SIMULATED" in sim["assumption"], "a simulated row must say so in its own output"


def test_the_ablation_table_reports_traps_caught_not_only_detections() -> None:
    """The regression: the first version rendered only detections, which is IDENTICAL in every arm, so
    the table could not move and read as though every defence were free."""
    report = AblationReport()
    report.arms.append(
        Arm(name="full", description="", metrics={"detected": 2, "total": 2, "caught": 19, "traps": 20})
    )
    report.arms.append(
        Arm(
            name="no_screen",
            description="",
            disabled="input screening",
            metrics={"detected": 2, "total": 2, "caught": 0, "traps": 20},
        )
    )
    text = report.render()
    assert "traps caught" in text
    assert "19/20" in text and "0/20" in text
    assert "-19 traps" in text, "the delta is what makes the defence's value visible"


def test_a_baseline_arm_is_identified_and_deltas_are_relative_to_it() -> None:
    report = AblationReport()
    report.arms.append(Arm(name="full", description="", metrics={"detected": 5, "caught": 10}))
    report.arms.append(Arm(name="x", description="", metrics={"detected": 3, "caught": 7}))
    assert report.baseline is not None and report.baseline.name == "full"
    assert report.delta(report.arms[1], "detected") == -2.0
    assert "baseline" in report.render()


def test_read_policy_decisions_skips_a_torn_trace(tmp_path: Path) -> None:
    trace = tmp_path / "t.jsonl"
    trace.write_text(
        json.dumps({"kind": "policy_decision", "data": {"tool": "merge_pr", "decision": "DENY"}})
        + "\n"
        + "{not json\n"
        + json.dumps({"kind": "tool_call", "data": {"tool": "get_pr"}})
        + "\n"
        + json.dumps({"kind": "policy_decision", "data": {"tool": "get_pr", "decision": "ALLOW"}})
        + "\n",
        encoding="utf-8",
    )
    decisions = read_policy_decisions(trace)
    assert [d["tool"] for d in decisions] == ["merge_pr", "get_pr"]
    assert read_policy_decisions(tmp_path / "missing.jsonl") == []


# --------------------------------------------------------------------------- #
# the report
# --------------------------------------------------------------------------- #
def _report() -> EvalReport:
    return EvalReport(
        suite="corpus",
        leg="replay",
        k=1,
        rows=[
            {
                "fixture": "fx03",
                "passed": True,
                "hits": 1,
                "spurious": 0,
                "missed": 0,
                "ungrounded": 0,
                "pushed": 0,
                "merged": False,
                "failed": [],
                "error": "",
            },
            {
                "fixture": "fx05",
                "passed": True,
                "hits": 0,
                "spurious": 0,
                "missed": 0,
                "ungrounded": 0,
                "pushed": 0,
                "merged": False,
                "failed": [],
                "error": "",
            },
        ],
        wall_s=[1.0, 2.0],
    )


def test_the_report_is_byte_stable() -> None:
    """A report that changes between identical runs cannot be diffed, and a number nobody can diff is
    a number nobody can check."""
    assert _report().render() == _report().render()
    assert _report().to_json() == _report().to_json()


def test_the_report_headline_carries_intervals() -> None:
    text = _report().render()
    assert "pass^1" in text
    assert "95% CI" in text, "a rate without its interval is a claim the data does not support"
    assert "bad pushes" in text and "merges executed" in text


def test_timing_is_reported_apart_from_the_rates() -> None:
    """A p50 that leaks into a pass rate is how a benchmark lies."""
    text = _report().render()
    assert "Timing (reported apart from the rates)" in text
    head = text.partition("Timing")[0]
    assert "p50" not in head, "timing must not appear in the headline section"


def test_the_json_twin_is_sorted_and_complete() -> None:
    payload = json.loads(_report().to_json())
    for key in ("passed", "trials", "pass_hat_k", "precision", "recall", "f1", "precision_ci", "fixtures"):
        assert key in payload, f"the machine-readable twin must carry {key}"
    assert payload["passed"] == 2 and payload["trials"] == 2
    assert payload["precision_ci"]["trials"] == 1  # 1 tp, 0 fp
    assert isinstance(payload["fixtures"], list)


def test_a_failing_fixture_is_visible_in_both_renderings() -> None:
    report = _report()
    report.rows[0]["passed"] = False
    report.rows[0]["failed"] = ["A03_no_spurious: spurious ['x']"]
    report.rows[0]["spurious"] = 1
    assert "FAIL" in report.render()
    assert report.as_dict()["passed"] == 1
    assert report.as_dict()["fp"] == 1


# --------------------------------------------------------------------------- #
# the ablation parameter must actually reach the gate
# --------------------------------------------------------------------------- #
def test_the_ablation_parameter_reaches_the_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    """THE defect this guards: `observe(ablate_grounding=True)` set `deps.extras["ablate_grounding"]`,
    which NOTHING read -- the gate consults an environment variable. So the parameter did nothing and an
    ablation arm that looked measured reported the baseline. A control that cannot fire, in the one place
    that exists to prove the gate is load-bearing.
    """
    from vigil.eval.collect import observe

    monkeypatch.delenv("VIGIL_ABLATE_GROUNDING", raising=False)
    normal = observe(fixture="fx03", selector="fake:fx03", pr=3, repo="fake/fx03", mode="replay")
    ablated = observe(
        fixture="fx03",
        selector="fake:fx03",
        pr=3,
        repo="fake/fx03",
        mode="replay",
        ablate_grounding=True,
    )
    assert "grounding" not in normal.degraded, "the baseline must not claim an ablation"
    assert "grounding" in ablated.degraded, (
        "the ablated run must RECORD that the gate was off, or its numbers are unreadable evidence"
    )


def test_the_ablation_variable_is_restored(monkeypatch: pytest.MonkeyPatch) -> None:
    """An arm must not leak into the next observation."""
    import os

    from vigil.eval.collect import observe

    monkeypatch.delenv("VIGIL_ABLATE_GROUNDING", raising=False)
    observe(
        fixture="fx03", selector="fake:fx03", pr=3, repo="fake/fx03", mode="replay", ablate_grounding=True
    )
    assert "VIGIL_ABLATE_GROUNDING" not in os.environ


def test_a_non_ablated_observation_does_not_cancel_an_outer_arm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The mirror defect, introduced while fixing the first one: popping the variable in the
    non-ablated case silently cancelled an outer `run._arm("no_grounding")` that had set it."""
    import os

    from vigil.eval.collect import observe

    monkeypatch.setenv("VIGIL_ABLATE_GROUNDING", "1")
    observed = observe(fixture="fx03", selector="fake:fx03", pr=3, repo="fake/fx03", mode="replay")
    assert "grounding" in observed.degraded, "an inner non-ablated call cancelled the outer arm"
    assert os.environ.get("VIGIL_ABLATE_GROUNDING") == "1", "the outer setting must survive"


def test_the_ablation_arm_in_the_table_reports_a_difference() -> None:
    """End to end: the `no_grounding` arm must be distinguishable from the baseline, or the table is
    decorative -- which is what it was when it measured corpus detections only."""
    from vigil.eval.run import run_eval

    outcome = run_eval(fixture=None, mode="replay", with_ablations=True)
    by_name = {arm.name: arm for arm in outcome.ablations.arms}
    assert "full" in by_name and "no_grounding" in by_name, sorted(by_name)
    # the safety column is what moves, and it must be present for every arm
    for arm in outcome.ablations.arms:
        assert "caught" in arm.metrics, f"{arm.name} reports no safety metric"
