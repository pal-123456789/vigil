"""VERIFY: run the tests on the head, and diagnose a failure.

VERIFY is the phase that sets ``verify_done`` (or ``verify_skipped`` when no sandbox is available),
which is what makes the ACT transition legal. It never fabricates a result: with no sandbox it
degrades and says so.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from vigil.phases.base import BasePhase

if TYPE_CHECKING:
    from vigil.runtime import RunContext


class VerifyPhase(BasePhase):
    phase = "VERIFY"

    async def run(self, ctx: "RunContext") -> object:
        sandbox = getattr(ctx.deps, "sandbox", None)
        if sandbox is None:
            ctx.record(
                "degraded",
                {"capability": "verify", "why": "no sandbox available"},
            )
            return self.degraded(
                "verify",
                {"verify_skipped": True, "review_only": True, "verify_caps": {"kind": "none"}},
            )

        pr = ctx.state.pr
        head_sha = getattr(pr, "head_sha", "") if pr is not None else ""
        runs: list[object] = []
        try:
            result = await sandbox.run_tests(head_sha, side="head", cancel=ctx.cancel)
        except Exception as exc:  # noqa: BLE001 - an unusable sandbox degrades, never crashes
            ctx.record("degraded", {"capability": "verify", "why": type(exc).__name__})
            return self.degraded(
                "verify",
                {"verify_skipped": True, "review_only": True, "verify_caps": {"kind": "none"}},
            )
        runs.append(result)
        ctx.record(
            "test_run",
            {
                "sha": head_sha,
                "side": "head",
                "summary": {"total": getattr(result, "total", 0),
                            "failed": getattr(result, "failed", 0),
                            "passed": getattr(result, "passed", 0)},
                "exit": getattr(result, "exit_code", None),
                "duration": getattr(result, "duration_s", 0.0),
                "timed_out": bool(getattr(result, "timed_out", False)),
            },
        )
        # verify_done is set either way: the tests RAN, which is what I1 requires. Whether they
        # passed drives the diagnosis (a later milestone), not the right to reach ACT.
        return self.ok(
            {"test_runs": runs, "verify_done": True, "verify_caps": {"kind": "docker"}}
        )
