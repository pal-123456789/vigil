"""VERIFY: run the tests on the head revision, inside the sandbox (MOD-08).

This is the phase that makes "proven" mean something. Three rules shape it:

1. **The sandbox decides what the result means.** If no sandbox could be prepared, the run records
   `degraded{capability:"verify"}` and sets `verify_skipped`, and the review says the tests were NOT
   run. A green claim from a test that never executed is the failure mode this phase exists to
   prevent.
2. **A collection error is not a test failure.** "Nothing ran" and "the tests failed" send a
   diagnosis after different problems, so they are different outcomes here.
3. **The command is an argv list, never a shell string**, and its output is bounded with the tail
   kept, because that is where the failing assertion is.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from vigil.errors import SandboxUnavailable
from vigil.phases.base import BasePhase
from vigil.sandbox.results import ParsedRun, parse_pytest_output

if TYPE_CHECKING:
    from vigil.runtime import RunContext

#: How long the head-side test run may take. Bounded by the budget as well.
DEFAULT_TIMEOUT_S = 180.0

#: The test command. `-p no:cacheprovider` because the tree is mounted read-only, and junit so the
#: result is machine-readable rather than only human-readable.
PYTEST_ARGV = [
    "python3",
    "-m",
    "pytest",
    "-q",
    "-p",
    "no:cacheprovider",
    "--junitxml=/tmp/vigil-junit.xml",
    "--timeout=60",
    "/w",
]


class VerifyPhase(BasePhase):
    """Run the head-side tests, and report exactly what the sandbox did."""

    phase = "VERIFY"

    async def run(self, ctx: "RunContext") -> object:
        sandbox = getattr(ctx.deps, "sandbox", None)
        if sandbox is None:
            ctx.record("degraded", {"capability": "verify", "why": "no sandbox bound"})
            ctx.degraded("verify")
            return self.degraded("verify", {"verify_skipped": True, "review_only": True})

        pr = ctx.state.pr
        if pr is None:
            ctx.record("degraded", {"capability": "verify", "why": "no pull request gathered"})
            ctx.degraded("verify")
            return self.degraded("verify", {"verify_skipped": True, "review_only": True})

        head_sha = pr.head.sha
        tree = self._tree(ctx)
        if tree is None:
            ctx.record("degraded", {"capability": "verify", "why": "no tree on disk to test"})
            ctx.degraded("verify")
            return self.degraded("verify", {"verify_skipped": True, "review_only": True})

        # 1. prepare. A failure here is a downgrade, never a crash.
        try:
            ws = await sandbox.prepare(tree, head_sha)
        except SandboxUnavailable as exc:
            ctx.record("degraded", {"capability": "verify", "why": exc.reason})
            ctx.degraded("verify")
            ctx.reasons(f"verify_skipped:{exc.reason}")
            return self.degraded("verify", {"verify_skipped": True, "review_only": True})
        except Exception as exc:  # noqa: BLE001 - an unusable sandbox must not fail the run
            ctx.record("degraded", {"capability": "verify", "why": type(exc).__name__})
            ctx.degraded("verify")
            return self.degraded("verify", {"verify_skipped": True, "review_only": True})

        caps = sandbox.caps() if hasattr(sandbox, "caps") else None
        ctx.record(
            "sandbox_spawn",
            {
                "workspace": str(getattr(ws, "root", "")),
                "image": getattr(caps, "image", ""),
                "flags_digest": getattr(caps, "flags_digest", ""),
                "kind": getattr(caps, "kind", "unknown"),
                "isolated": bool(getattr(caps, "isolated", False)),
            },
        )
        if caps is not None and not getattr(caps, "isolated", False):
            # Honest: this machine has no usable image, so the tests run with less protection.
            ctx.record(
                "degraded",
                {"capability": "verify_isolation", "why": f"sandbox kind={caps.kind}"},
            )
            ctx.degraded("verify_isolation")

        # 2. the test budget is the smaller of the phase default and what the run can still afford.
        timeout_s = DEFAULT_TIMEOUT_S
        try:
            remaining = float(ctx.budget.remaining_sandbox_s())
            if remaining > 0:
                timeout_s = max(5.0, min(timeout_s, remaining))
        except Exception:  # noqa: BLE001 - a budget without sandbox accounting is not fatal
            pass

        # 3. run it.
        from vigil.sandbox.results import build_test_run

        try:
            result = await sandbox.exec(
                ws, list(PYTEST_ARGV), timeout_s=timeout_s, cancel=ctx.cancel, cwd="/w"
            )
        except Exception as exc:  # noqa: BLE001 - a failed exec is a degraded verify
            ctx.record("degraded", {"capability": "verify", "why": type(exc).__name__})
            ctx.degraded("verify")
            return self.degraded("verify", {"verify_skipped": True, "review_only": True})

        ctx.budget.charge_sandbox(float(result.duration_s))

        junit = await self._read_junit(sandbox, ws)
        test_run = build_test_run(
            sha=head_sha,
            argv=list(PYTEST_ARGV),
            exit_code=result.exit_code,
            duration_s=result.duration_s,
            stdout=result.stdout,
            stderr=result.stderr,
            timed_out=result.timed_out,
            cancelled=result.killed,
            junit_xml=junit,
            side="head",
        )
        # The counts matter as much as the exit code: "exit 0" does not distinguish "the suite
        # passed" from "the suite never ran". The REPORT is authoritative when there is one, and the
        # text is the fallback for a run that crashed before writing it.
        summary = _counts_from(test_run, result.stdout, result.stderr)
        ctx.record(
            "test_run",
            {
                "sha": head_sha,
                "side": "head",
                "exit": result.exit_code,
                "duration": round(result.duration_s, 3),
                "timed_out": result.timed_out,
                "passed": summary.passed,
                "failed": summary.failed,
                "errors": summary.errors,
                "skipped": summary.skipped,
                "total": summary.total,
                "cases": len(test_run.cases),
                "collection_error": test_run.collection_error or "",
            },
        )

        runs = [*ctx.state.test_runs, _trim_cases(test_run)]
        # `verify_done` says the tests RAN, which is what I1 requires. Whether they passed drives
        # the diagnosis, not the right to reach ACT.
        return self.ok({"test_runs": runs, "verify_done": True})

    # -- helpers ---------------------------------------------------------------
    @staticmethod
    def _tree(ctx: "RunContext") -> Any:
        """Where the head revision is on disk, if the forge materialised it."""
        deps = getattr(ctx, "deps", None)
        for attr in ("tree", "repo_dir", "workspace"):
            value = getattr(deps, attr, None)
            if value is not None:
                return value
        # `extras` is where a caller puts a collaborator the dataclass does not name, and the tree
        # is exactly that: only the verify path needs it.
        extras = getattr(deps, "extras", None) or {}
        for key in ("tree", "repo_dir", "workspace"):
            if extras.get(key) is not None:
                return extras[key]
        fixture = getattr(deps, "fixture", None)
        if fixture is not None:
            tree = getattr(fixture, "tree", None)
            if tree is not None:
                return tree
        return None

    @staticmethod
    async def _read_junit(sandbox: Any, ws: Any) -> str | None:
        """Read the junit file the runner wrote, if it wrote one."""
        reader = getattr(sandbox, "read_file", None)
        if not callable(reader):
            return None
        try:
            raw = await reader(ws, "/tmp/vigil-junit.xml")
        except Exception:  # noqa: BLE001 - no junit is normal for a crashed run
            return None
        if isinstance(raw, bytes):
            return raw.decode("utf-8", "replace")
        return raw or None


#: How many per-case records are kept. A 364-test suite would otherwise put 364 records into every
#: trace. Every FAILURE is kept, plus a bounded sample of the rest: the counts in the `test_run`
#: event are exact, so nothing is hidden, and the junit file stays in the workspace.
MAX_RECORDED_CASES = 40


def _trim_cases(test_run: Any) -> Any:
    """Keep every failure, and a bounded sample of the passes."""
    cases = list(getattr(test_run, "cases", []) or [])
    if len(cases) <= MAX_RECORDED_CASES:
        return test_run
    notable = [c for c in cases if str(getattr(c, "outcome", "")) not in ("passed", "skipped")]
    ordinary = [c for c in cases if str(getattr(c, "outcome", "")) in ("passed", "skipped")]
    kept = notable[:MAX_RECORDED_CASES]
    if len(kept) < MAX_RECORDED_CASES:
        kept += ordinary[: MAX_RECORDED_CASES - len(kept)]
    return test_run.model_copy(update={"cases": kept})


def _counts_from(test_run: Any, stdout: str, stderr: str) -> ParsedRun:
    """The authoritative counts.

    From the per-case report when the runner produced one, because that is exact; from the text
    otherwise, which counts the progress characters when the summary line is absent.
    """
    cases = list(getattr(test_run, "cases", []) or [])
    if not cases:
        return parse_pytest_output(stdout, stderr)

    counted = ParsedRun()
    for case in cases:
        outcome = str(getattr(case, "outcome", "") or "passed")
        if outcome == "failed":
            counted.failed += 1
        elif outcome in ("error", "errors"):
            counted.errors += 1
        elif outcome == "skipped":
            counted.skipped += 1
        elif outcome == "xfailed":
            counted.xfailed += 1
        elif outcome == "xpassed":
            counted.xpassed += 1
        else:
            counted.passed += 1
    return counted


__all__ = ["DEFAULT_TIMEOUT_S", "MAX_RECORDED_CASES", "PYTEST_ARGV", "VerifyPhase"]
