"""PLAN: produce the trusted plan.

The plan is the only place a tool's *legitimacy* comes from (policy row 8, R-PLAN). Its objectives
come from a fixed vocabulary chosen by code, never from the pull-request text, so an instruction
inside a PR body cannot add a step.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from vigil.phases.base import BasePhase

if TYPE_CHECKING:
    from vigil.runtime import RunContext

#: The closed vocabulary of step objectives. A model may order these; it may not invent one.
OBJECTIVES = (
    "read_diff",
    "read_ci",
    "screen_inputs",
    "analyze",
    "verify",
    "act",
    "summarize",
)


def build_steps(tools: list[str]) -> list[dict[str, object]]:
    """A minimal, deterministic plan over the tools that are actually registered."""
    steps: list[dict[str, object]] = []
    plan: tuple[tuple[str, tuple[str, ...]], ...] = (
        ("read_diff", ("get_pr", "get_diff")),
        ("read_ci", ("get_ci_state",)),
        ("screen_inputs", ("screen_text",)),
        ("analyze", ("run_analyzers",)),
        ("verify", ("run_tests",)),
        ("act", ("stage_review",)),
        ("summarize", ("submit_review",)),
    )
    for i, (objective, wanted) in enumerate(plan, start=1):
        present = [t for t in wanted if t in tools]
        if present:
            steps.append({"id": f"S{i}", "objective": objective, "tools": present})
    return steps


class PlanPhase(BasePhase):
    phase = "PLAN"

    async def run(self, ctx: "RunContext") -> object:
        registered = list(getattr(ctx.deps, "tool_names", lambda: [])() or [])
        if not registered:
            registered = sorted(
                getattr(getattr(ctx, "_dispatcher", None), "registry", None).names()
                if getattr(getattr(ctx, "_dispatcher", None), "registry", None) is not None
                else []
            )
        steps = build_steps(registered)
        if not steps:
            # Nothing reviewable: this is the `unreadable` transition, which escalates.
            return self.escalate("nothing_to_review")
        ctx.record(
            "plan",
            {"steps": steps, "trusted_inputs": ["diff", "ci", "base_config"]},
        )
        return self.ok({"plan": steps})
