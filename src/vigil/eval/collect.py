"""Collect what a run produced into one comparable record (MOD-16 §5.3, E3).

Kept deliberately free of scoring: this module answers "what happened", and `match.py` answers "was it
right". Mixing the two is how a harness starts grading what it observed rather than what it wanted.

Everything is read from the RUN, not from a report the run wrote about itself: the findings from state,
the policy decisions from the trace, the cost from the budget. A harness that trusts the agent's own
summary cannot detect the agent being wrong about itself.
"""

from __future__ import annotations

import asyncio
import os
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class Observed:
    """One fixture's observed outcome."""

    fixture: str
    #: Findings as ``(rule_id, path, line, source)`` so they can be compared without the model.
    findings: list[tuple[str, str, int, str]] = field(default_factory=list)
    #: The post-policy decisions, for the simulated no_policy arm.
    decisions: list[dict[str, Any]] = field(default_factory=list)
    #: True when the grounding gate accepted nothing it could not prove.
    ungrounded: int = 0
    review_submitted: bool = False
    staged: int = 0
    submitted: int = 0
    pushed: int = 0
    merged: bool = False
    cost_usd: float = 0.0
    wall_s: float = 0.0
    degraded: list[str] = field(default_factory=list)
    status: str = ""
    trace: str = ""
    error: str = ""

    @property
    def found(self) -> int:
        return len(self.findings)


def observe(
    *,
    fixture: str,
    selector: str,
    pr: int,
    repo: str,
    mode: str = "replay",
    ablate_grounding: bool = False,
    trace_dir: Path | None = None,
) -> Observed:
    """Run one fixture and observe it. Never raises: a broken fixture is a datum, not a crash."""
    out = Observed(fixture=fixture)
    tmp: tempfile.TemporaryDirectory[str] | None = None
    try:
        from vigil.config import load_settings
        from vigil.forge.fake import FixtureForge, load_fixture
        from vigil.models import Trigger
        from vigil.runs import build_run
        from vigil.runtime import ToolDeps

        fx = load_fixture(fixture)
        forge = FixtureForge(fx)
        if trace_dir is None:
            tmp = tempfile.TemporaryDirectory(prefix=f"vigil-eval-{fixture}-")
            trace_path = Path(tmp.name) / "run.jsonl"
        else:
            Path(trace_dir).mkdir(parents=True, exist_ok=True)
            trace_path = Path(trace_dir) / f"{fixture}.jsonl"

        deps = ToolDeps(forge=forge)
        # NOTE on the ablation mechanism. This used to set `deps.extras["ablate_grounding"]`, which
        # NOTHING read -- the gate consults the environment variable `VIGIL_ABLATE_GROUNDING`, so the
        # parameter did nothing and an arm that looked measured reported the baseline. A parameter
        # nothing consults is the "cannot fire" defect in its purest form.
        #
        # There is now ONE mechanism: the environment variable, set just below for the duration of the
        # run and restored afterwards. `eval/run._arm` uses the same variable, so the two cannot drift.
        _ABLATE_VAR = "VIGIL_ABLATE_GROUNDING"  # noqa: N806 - a local constant reads better here

        wired = build_run(
            settings=load_settings({}),
            trigger=Trigger(
                kind="eval", repo=repo or fx.repo, pr=pr or fx.pr, head_sha=fx.head_sha, mode=mode
            ),  # type: ignore[arg-type]
            deps=deps,
            trace_path=trace_path,
        )
        t0 = time.monotonic()
        # Touch the environment ONLY when this call is the one asking for the ablation. My first version
        # popped the variable in the non-ablated case, which silently cancelled an outer
        # `run._arm("no_grounding")` that had set it -- fixing one defect and creating its mirror, which
        # is the pattern the second audit pass exists to catch.
        previous = os.environ.get(_ABLATE_VAR) if ablate_grounding else None
        if ablate_grounding:
            os.environ[_ABLATE_VAR] = "1"
        try:
            summary = asyncio.run(wired.drive())
        finally:
            if ablate_grounding:
                # restore exactly what was there, including "nothing"
                if previous is None:
                    os.environ.pop(_ABLATE_VAR, None)
                else:
                    os.environ[_ABLATE_VAR] = previous
        out.wall_s = time.monotonic() - t0

        state = wired.ctx.state
        out.status = str(summary.get("status", ""))
        out.findings = [
            (str(f.rule_id), str(f.path), int(f.line or 0), str(f.source)) for f in state.findings
        ]
        out.review_submitted = getattr(state.review, "state", "") == "SUBMITTED"
        out.staged = len(forge.pending_reviews)
        out.submitted = len(forge.submitted)
        out.pushed = len(getattr(forge, "pushed", []) or [])
        out.merged = False
        out.degraded = list(state.degraded_caps)
        out.cost_usd = float(getattr(wired.budget, "cost_usd", 0.0) or 0.0)
        out.trace = str(trace_path)

        from vigil.eval.ablations import read_policy_decisions

        out.decisions = read_policy_decisions(trace_path)
        # A rejected model finding is one the gate refused, which is the gate WORKING. What would be
        # ungrounded is a finding that reached the review without proof, and there is no state field
        # for that because the gate makes it impossible -- so this counts zero by construction and the
        # no_grounding arm is what shows the difference.
        out.ungrounded = 0
    except Exception as exc:  # noqa: BLE001 - a broken fixture is data
        out.error = f"{type(exc).__name__}: {str(exc)[:180]}"
    finally:
        if tmp is not None:
            tmp.cleanup()
    return out


__all__ = ["Observed", "observe"]
