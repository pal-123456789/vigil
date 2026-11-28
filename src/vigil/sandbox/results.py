"""Turn a sandbox run into a :class:`TestRun` (MOD-08 §5.7).

Two parsers, because a test run fails in two different ways:

* a **collection error** means no test ran at all -- an import failed, a fixture is broken. That is
  not the same as "the tests failed", and reporting it as failures would send a diagnosis after the
  wrong problem.
* **individual outcomes** come from the junit XML when the runner produced it, or from the summary
  line otherwise.

The summary-line fallback exists because a crashed run may not write junit at all, and a run that
tells you nothing is worse than one that tells you approximately.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

#: pytest's short summary, e.g. "3 failed, 10 passed, 2 skipped in 1.23s".
_SUMMARY_RE = re.compile(
    r"(?:(?P<failed>\d+) failed)?[,\s]*"
    r"(?:(?P<passed>\d+) passed)?[,\s]*"
    r"(?:(?P<skipped>\d+) skipped)?[,\s]*"
    r"(?:(?P<errors>\d+) error)?",
)
_COUNT_RE = re.compile(r"(\d+) (passed|failed|error|errors|skipped|xfailed|xpassed|deselected)")
_DURATION_RE = re.compile(r"in (\d+\.\d+)s")
_COLLECTION_RE = re.compile(r"errors? during collection|ERROR collecting|ImportError while loading")
_FAILED_NODE_RE = re.compile(r"^(FAILED|ERROR) (\S+)", re.MULTILINE)


@dataclass
class ParsedRun:
    """What a parser could work out, without committing to the model yet."""

    passed: int = 0
    failed: int = 0
    errors: int = 0
    skipped: int = 0
    xfailed: int = 0
    xpassed: int = 0
    duration_s: float = 0.0
    collection_error: str = ""
    failed_nodes: list[str] = field(default_factory=list)
    cases: list[dict[str, Any]] = field(default_factory=list)

    @property
    def total(self) -> int:
        return self.passed + self.failed + self.errors + self.skipped + self.xfailed + self.xpassed

    @property
    def green(self) -> bool:
        """Green means no failures and no errors, and at least one test actually ran."""
        return self.failed == 0 and self.errors == 0 and not self.collection_error and self.total > 0


def parse_pytest_output(stdout: str, stderr: str = "") -> ParsedRun:
    """Parse pytest's own output. Never raises: an unparseable run yields zeros, not a crash."""
    text = f"{stdout}\n{stderr}"
    run = ParsedRun()

    for count, kind in _COUNT_RE.findall(text):
        n = int(count)
        if kind == "passed":
            run.passed = max(run.passed, n)
        elif kind == "failed":
            run.failed = max(run.failed, n)
        elif kind in ("error", "errors"):
            run.errors = max(run.errors, n)
        elif kind == "skipped":
            run.skipped = max(run.skipped, n)
        elif kind == "xfailed":
            run.xfailed = max(run.xfailed, n)
        elif kind == "xpassed":
            run.xpassed = max(run.xpassed, n)

    duration = _DURATION_RE.search(text)
    if duration:
        run.duration_s = float(duration.group(1))

    if _COLLECTION_RE.search(text):
        # Keep the most informative line rather than the whole traceback.
        for line in text.splitlines():
            if "Error" in line and ("import" in line.lower() or "collect" in line.lower()):
                run.collection_error = line.strip()[:300]
                break
        else:
            run.collection_error = "collection failed"

    run.failed_nodes = [node for _, node in _FAILED_NODE_RE.findall(text)]

    if run.total == 0:
        # The summary line is not always present: a plugin, a warnings block or a truncated
        # capture can end the output before it. Without this fallback a suite of hundreds
        # reported `total: 0`, which is indistinguishable from "nothing ran". pytest prints one
        # character per test as it goes, so the progress output is a faithful fallback.
        counts = _count_progress(text)
        run.passed = counts["passed"]
        run.failed = counts["failed"]
        run.errors = counts["errors"]
        run.skipped = counts["skipped"]
        run.xfailed = counts["xfailed"]
        run.xpassed = counts["xpassed"]
    return run


#: One pytest progress line: dots and letters, optionally followed by ``[ 39%]``.
_PROGRESS_RE = re.compile(r"^[.sFExX]+(?:\s*\[\s*\d+%\])?\s*$")


def _count_progress(text: str) -> dict[str, int]:
    """Count pytest's progress characters: one character per test result."""
    out = {"passed": 0, "failed": 0, "errors": 0, "skipped": 0, "xfailed": 0, "xpassed": 0}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or not _PROGRESS_RE.match(stripped):
            continue
        for ch in stripped:
            if ch == ".":
                out["passed"] += 1
            elif ch == "F":
                out["failed"] += 1
            elif ch == "E":
                out["errors"] += 1
            elif ch == "s":
                out["skipped"] += 1
            elif ch == "x":
                out["xfailed"] += 1
            elif ch == "X":
                out["xpassed"] += 1
    return out


def parse_junit(xml_text: str) -> ParsedRun:
    """Parse junit XML, when the runner produced it.

    Parsed with defusedxml: this file is written by untrusted test code, and `lxml`/`ElementTree`
    would happily expand a billion-laughs entity.
    """
    import defusedxml.ElementTree as DET  # noqa: N814 - the documented safe alias

    run = ParsedRun()
    root = DET.fromstring(xml_text)
    for suite in root.iter("testsuite"):
        run.failed += int(suite.get("failures") or 0)
        run.errors += int(suite.get("errors") or 0)
        run.skipped += int(suite.get("skipped") or 0)
        run.passed += int(suite.get("tests") or 0) - (
            int(suite.get("failures") or 0) + int(suite.get("errors") or 0) + int(suite.get("skipped") or 0)
        )
        run.duration_s += float(suite.get("time") or 0.0)
    for case in root.iter("testcase"):
        outcome = "passed"
        message = None
        for child in case:
            tag = child.tag.lower()
            if tag == "failure":
                outcome = "failed"
                message = (child.get("message") or "")[:300]
            elif tag == "error":
                outcome = "error"
                message = (child.get("message") or "")[:300]
            elif tag == "skipped":
                outcome = "skipped"
                message = (child.get("message") or "")[:300]
        node = f"{case.get('classname', '')}::{case.get('name', '')}".lstrip(":")
        run.cases.append(
            {
                "nodeid": node,
                "outcome": outcome,
                "duration_s": float(case.get("time") or 0.0),
                "message": message,
            }
        )
        if outcome in ("failed", "error"):
            run.failed_nodes.append(node)
    run.passed = max(run.passed, 0)
    return run


def build_test_run(
    *,
    sha: str,
    argv: list[str],
    exit_code: int | None,
    duration_s: float,
    stdout: str,
    stderr: str,
    timed_out: bool,
    cancelled: bool,
    junit_xml: str | None = None,
    side: str = "head",
    source: str = "sandbox",
    patch_digest: str | None = None,
    runner: str = "pytest",
) -> Any:
    """Assemble a :class:`TestRun`, preferring junit and falling back to the summary line."""
    # Start from the summary line, then let junit refine the CASE list. The two disagree on
    # purpose: junit reports an import failure as an error test case, while only pytest's own output
    # says "errors during collection". Reporting the first as ordinary failures would send a
    # diagnosis after the wrong problem.
    parsed = parse_pytest_output(stdout, stderr)
    if junit_xml:
        try:
            from_junit = parse_junit(junit_xml)
        except Exception:  # noqa: BLE001 - a malformed junit must not lose the run
            from_junit = None
        if from_junit is not None:
            collection_error = parsed.collection_error
            failed_nodes = parsed.failed_nodes
            parsed = from_junit
            parsed.collection_error = collection_error or parsed.collection_error
            if failed_nodes:
                parsed.failed_nodes = failed_nodes

    from vigil.models import TestCase, TestRun

    cases = [TestCase(**c) for c in parsed.cases]
    log = (stdout or "")[-4_000:] + (("\n" + stderr[-2_000:]) if stderr else "")
    return TestRun(
        sha=sha,
        command=list(argv),
        exit_code=exit_code,
        duration_s=round(duration_s, 3),
        cases=cases,
        log_tail=log[-6_000:],
        timed_out=timed_out,
        cancelled=cancelled,
        oom=False,
        runner=runner,  # type: ignore[arg-type]
        side=side,  # type: ignore[arg-type]
        source=source,  # type: ignore[arg-type]
        collection_error=parsed.collection_error or None,
        patch_digest=patch_digest,
    )


__all__ = ["ParsedRun", "build_test_run", "parse_junit", "parse_pytest_output"]
