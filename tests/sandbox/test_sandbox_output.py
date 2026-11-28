"""Regression tests for sandbox output handling.

Two defects found by adversarial passes, both about `truncated` telling the truth:

* `communicate()` buffered EVERY byte before the cap was applied, so a child printing in a loop cost
  the parent 111 MB -- a limit applied after the resource is consumed is not a limit;
* on a TIMEOUT the output was discarded and `truncated` reported False, which threw away exactly the
  traceback a failing-test diagnosis needs while claiming nothing had been dropped.
"""

from __future__ import annotations

import asyncio
import resource
from pathlib import Path

import pytest

from vigil.sandbox.process import ProcessSandbox


def _sandbox(tmp_path: Path) -> tuple[ProcessSandbox, object]:
    tree = tmp_path / "tree"
    tree.mkdir(parents=True, exist_ok=True)
    (tree / "x").write_text("x", encoding="utf-8")
    sandbox = ProcessSandbox(root=tmp_path / "box")
    ws = asyncio.run(sandbox.prepare(tree, "a" * 40))
    return sandbox, ws


def _run(tmp_path: Path, argv: list[str], *, timeout_s: float = 20, cap: int = 2_000_000) -> object:
    sandbox, ws = _sandbox(tmp_path)

    async def go() -> object:
        try:
            return await sandbox.exec(ws, argv, timeout_s=timeout_s, max_output=cap)
        finally:
            await sandbox.close()

    return asyncio.run(go())


# --------------------------------------------------------------------------- #
# the cap
# --------------------------------------------------------------------------- #
def test_output_exactly_at_the_cap_is_not_marked_truncated(tmp_path: Path) -> None:
    result = _run(tmp_path, ["python3", "-c", "import sys; sys.stdout.write('y'*100)"], cap=100)
    assert len(result.stdout) == 100
    assert result.truncated is False


def test_output_one_over_the_cap_is_marked_truncated(tmp_path: Path) -> None:
    result = _run(tmp_path, ["python3", "-c", "import sys; sys.stdout.write('y'*101)"], cap=100)
    assert len(result.stdout) == 100
    assert result.truncated is True


def test_the_cap_does_not_let_the_parent_buffer_everything(tmp_path: Path) -> None:
    """The regression: 60 MB from the child cost the parent 111 MB before the fix.

    The cap must bound MEMORY, not only what is reported. The assertion is deliberately loose -- this
    is not a benchmark -- but 40 MB fails loudly against the old behaviour.
    """
    script = tmp_path / "big.py"
    script.write_text(
        "import sys\nfor _ in range(60000):\n    sys.stdout.write('x' * 1000)\n", encoding="utf-8"
    )
    before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    result = _run(tmp_path, ["python3", str(script)], timeout_s=180, cap=2000)
    grew_mb = (resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - before) / 1024
    assert result.truncated is True
    assert len(result.stdout) <= 2000
    assert grew_mb < 40, f"the parent buffered {grew_mb:.1f} MB; the cap must bound memory"


def test_the_tail_is_kept_because_the_failure_is_at_the_end(tmp_path: Path) -> None:
    result = _run(
        tmp_path,
        ["python3", "-c", "print('x' * 400); print('LAST-MARKER')"],
        cap=60,
    )
    assert result.stdout.rstrip().endswith("LAST-MARKER")
    assert result.truncated is True


# --------------------------------------------------------------------------- #
# the timeout
# --------------------------------------------------------------------------- #
def test_a_timeout_keeps_what_the_child_printed(tmp_path: Path) -> None:
    """The regression: a child printed a traceback, was killed for taking too long, and the sandbox
    returned NOTHING while reporting `truncated: False`. A timeout's traceback is the most useful
    output there is."""
    script = tmp_path / "slow.py"
    script.write_text(
        "import sys, time\n"
        "print('Traceback (most recent call last):')\n"
        "print('  AssertionError: 1 != 2')\n"
        "sys.stdout.flush()\n"
        "time.sleep(300)\n",
        encoding="utf-8",
    )
    result = _run(tmp_path, ["python3", str(script)], timeout_s=2)
    assert result.timed_out is True
    assert "AssertionError" in result.stdout, "the pre-timeout output must be kept"
    assert result.truncated is True, "output was cut short, so truncated must say so"
    assert result.exit_code is None
    assert result.ok is False


def test_a_timeout_does_not_block_for_long(tmp_path: Path) -> None:
    """A killed process must be reported promptly; the sandbox cannot hold a run open."""
    import time

    script = tmp_path / "slow2.py"
    script.write_text("import time\ntime.sleep(300)\n", encoding="utf-8")
    t0 = time.monotonic()
    result = _run(tmp_path, ["python3", str(script)], timeout_s=1)
    elapsed = time.monotonic() - t0
    assert result.timed_out is True
    assert elapsed < 20, f"the timeout took {elapsed:.1f}s to return"


def test_stderr_is_captured_separately(tmp_path: Path) -> None:
    result = _run(tmp_path, ["python3", "-c", "import sys; sys.stderr.write('e'*50)"])
    assert result.stdout == ""
    assert len(result.stderr) >= 50
    assert result.truncated is False


def test_a_non_zero_exit_still_reports_its_output(tmp_path: Path) -> None:
    result = _run(tmp_path, ["python3", "-c", "import sys; print('before'); raise SystemExit(3)"])
    assert result.exit_code == 3
    assert "before" in result.stdout
    assert result.truncated is False


@pytest.mark.parametrize("code", ["import sys; sys.stdout.write('z' * 200)"])
def test_many_small_chunks_are_capped_correctly(tmp_path: Path, code: str) -> None:
    """The collector reads 64 KB at a time; a small cap must still apply across many reads."""
    script = tmp_path / "chunks.py"
    script.write_text(
        "import sys\nfor _ in range(200):\n    sys.stdout.write('z' * 1)\n    sys.stdout.flush()\n",
        encoding="utf-8",
    )
    result = _run(tmp_path, ["python3", str(script)], cap=50)
    assert len(result.stdout) == 50
    assert result.truncated is True
