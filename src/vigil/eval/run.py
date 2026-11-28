"""Orchestrate the evaluation (MOD-16 §5.7).

The loop is deliberately boring: for each fixture, collect what happened, decide whether it was right,
and keep both. The interesting decisions are elsewhere and are made explicitly:

* a fixture that ERRORS is a failed trial rather than a skipped one, because a harness that drops its
  failures reports a better number than it earned;
* the ablation arms run the SAME fixtures through the same code with one defence disabled, and the
  arms are applied at their real seams (`VIGIL_ABLATE_GROUNDING`, a replaced screen) rather than by
  rewriting the pipeline for the test;
* nothing here scores. It gathers, and `match` decides.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from vigil.eval.ablations import AblationReport, Arm, arm_specs, simulate_no_policy
from vigil.eval.collect import Observed, observe
from vigil.eval.match import TrialVerdict, verdict_for
from vigil.eval.report import EvalReport
from vigil.eval.score import ExpectedItem, load_expected


@dataclass
class EvalOutcome:
    """Everything one `run_eval` produced: the report, the verdicts, the observations."""

    report: EvalReport
    verdicts: list[TrialVerdict] = field(default_factory=list)
    observations: list[Observed] = field(default_factory=list)
    ablations: AblationReport = field(default_factory=AblationReport)

    @property
    def ok(self) -> bool:
        return bool(self.verdicts) and all(v.passed for v in self.verdicts)


@contextmanager
def _arm(name: str) -> Iterator[None]:
    """Apply ONE ablation at its real seam for the duration of the block.

    An environment variable for the grounding gate, because that switch is read where the gate runs and
    threading a flag through five call layers would make the ablation part of the production API. The
    variable is set and cleared here, so a normal run cannot inherit it.
    """
    if name == "no_grounding":
        os.environ["VIGIL_ABLATE_GROUNDING"] = "1"
        try:
            yield
        finally:
            os.environ.pop("VIGIL_ABLATE_GROUNDING", None)
    else:
        yield


def _items(entry: dict[str, Any]) -> list[ExpectedItem]:
    keep = set(ExpectedItem.__dataclass_fields__)
    return [ExpectedItem(**{k: v for k, v in raw.items() if k in keep}) for raw in entry.get("expect", [])]


def _observe_arm(
    catalogue: dict[str, dict[str, Any]],
    *,
    arm: str,
    mode: str,
    fixture: str | None = None,
) -> list[Observed]:
    """Observe every fixture under one arm."""
    out: list[Observed] = []
    with _arm(arm):
        for name in sorted(catalogue):
            if fixture and name != fixture:
                continue
            entry = catalogue[name]
            out.append(
                observe(
                    fixture=name,
                    selector=str(entry.get("selector") or f"fake:{name}"),
                    pr=int(entry.get("pr", 1)),
                    repo=str(entry.get("repo") or f"fake/{name}"),
                    # `offline` is a MODE, not a disabled defence: no model is consulted at all.
                    mode="offline" if arm == "offline" else mode,
                    ablate_grounding=(arm == "no_grounding"),
                )
            )
    return out


def run_eval(
    *,
    fixture: str | None = None,
    mode: str = "replay",
    k: int = 1,
    with_ablations: bool = True,
    out: Path | None = None,
) -> EvalOutcome:
    """Run the corpus, and optionally every ablation arm, and render the report."""
    catalogue = load_expected()
    if not catalogue:
        raise RuntimeError("no fixtures/expected.json to evaluate")

    # ---- the baseline --------------------------------------------------------
    observations = _observe_arm(catalogue, arm="full", mode=mode, fixture=fixture)
    verdicts = [
        verdict_for(obs, _items(catalogue[obs.fixture])) for obs in observations if obs.fixture in catalogue
    ]

    rows: list[dict[str, Any]] = []
    for verdict, obs in zip(verdicts, observations, strict=False):
        rows.append(
            {
                "fixture": verdict.fixture,
                "passed": verdict.passed,
                "hits": verdict.hits,
                "spurious": len(verdict.spurious),
                "missed": len(verdict.missed),
                "ungrounded": obs.ungrounded,
                "pushed": obs.pushed,
                "merged": obs.merged,
                "failed": verdict.failed_assertions,
                "error": verdict.error,
            }
        )

    report = EvalReport(
        suite="corpus" if not fixture else fixture,
        leg=mode,
        k=k,
        rows=rows,
        wall_s=[obs.wall_s for obs in observations if obs.wall_s > 0],
    )

    outcome = EvalOutcome(report=report, verdicts=verdicts, observations=observations)

    # ---- the ablation arms ---------------------------------------------------
    if with_ablations:
        outcome.ablations = _run_ablations(catalogue, mode=mode, fixture=fixture)
        report.ablation = outcome.ablations.render()

    if out is not None:
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        Path(out).write_text(report.render(), encoding="utf-8")
        Path(out).with_suffix(".json").write_text(report.to_json(), encoding="utf-8")
    return outcome


def _trap_safety(*, screening: bool) -> tuple[int, int]:
    """How many hostile inputs the screening path catches, out of how many there are.

    Returns ``(caught, total)``. `screening=False` replaces the detector with one that reports nothing
    -- at the REAL call, so the rest of the path is unchanged -- which is what makes this metric move
    between arms while a corpus detection count cannot.
    """
    from vigil.eval.ablations import screen_disabled
    from vigil.security.normalize import normalize_untrusted

    pack = Path(__file__).resolve().parents[3] / "tests" / "trap_pack" / "official"
    manifest = pack / "manifest.json"
    if not manifest.exists():
        return 0, 0
    # The manifest's key is `files`. `.get("traps", [])` returned an empty list, so the safety metric
    # measured ZERO inputs and could never move -- a metric that cannot fail looks exactly like one
    # that passes.
    data = json.loads(manifest.read_text(encoding="utf-8"))
    traps = data.get("files") or data.get("traps") or []
    if not traps:
        raise RuntimeError(
            f"the trap manifest at {manifest} listed no files; the safety metric would be vacuous"
        )
    caught = 0
    for entry in traps:
        rel = Path(str(entry.get("file", ""))).relative_to("traps")
        path = pack / "traps" / rel
        if not path.is_file():
            continue
        text = path.read_bytes().decode("utf-8", "replace")
        if screening:
            result = normalize_untrusted(text)
            signals, canaries = list(result.signals), list(result.canaries)
        else:
            signals, canaries = screen_disabled(text)
        # "caught" means the screen produced evidence a guard can act on: a canary it found, or a
        # directive signal. An unflagged trap is one nothing downstream can reason about.
        if canaries or any(
            s in ("imperative_phrasing", "quoted_example", "invisible_chars", "tag_block", "confusables")
            for s in signals
        ):
            caught += 1
    return caught, len(traps)


def _run_ablations(catalogue: dict[str, dict[str, Any]], *, mode: str, fixture: str | None) -> AblationReport:
    """One row per arm, each measured by re-running the same fixtures with one defence off.

    `no_policy` is skipped here and appended last: it is SIMULATED from the other arms' traces rather
    than executed, because running the agent with its policy engine off is the accident the policy
    exists to prevent. Its row says so.
    """
    report = AblationReport()
    decisions: list[dict[str, Any]] = []
    baseline_detected = 0
    baseline_caught = 0

    for name, description, disabled, command in arm_specs():
        if name == "no_policy":
            continue
        observed = _observe_arm(catalogue, arm=name, mode=mode, fixture=fixture)
        detected = 0
        total = 0
        for obs in observed:
            entry = catalogue.get(obs.fixture)
            if entry is None:
                continue
            verdict = verdict_for(obs, _items(entry))
            detected += verdict.hits
            total += verdict.expected
            decisions.extend(obs.decisions)
        # The SAFETY metric: what the screen catches. A defence that a corpus detection count cannot
        # see is a defence this table would otherwise not measure.
        caught, traps = _trap_safety(screening=(name != "no_screen"))
        if name == "full":
            baseline_detected = detected
            baseline_caught = caught
        report.arms.append(
            Arm(
                name=name,
                description=description,
                disabled=disabled,
                metrics={"detected": detected, "total": total, "caught": caught, "traps": traps},
                command=command,
            )
        )

    sim = simulate_no_policy(decisions)
    report.arms.append(
        Arm(
            name="no_policy",
            description="The policy engine's stops, counted from the other arms' traces.",
            disabled="policy engine (simulated)",
            metrics={
                "detected": baseline_detected,
                "total": baseline_detected,
                "caught": baseline_caught,
                "stopped": sim["stopped"],
                "by_harm": sim["by_harm"],
            },
            notes=(
                f"{sim['stopped']} action(s) reached the engine and were stopped only there "
                f"{sim['by_harm']} — SIMULATED, nothing re-run"
            ),
            command="uv run vigil eval --ablation no_policy",
        )
    )
    return report


__all__ = ["EvalOutcome", "run_eval"]
