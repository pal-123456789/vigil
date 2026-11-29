"""Running the quickstart twice must work, and must not destroy the first trace.

The README's quickstart writes `--trace-dir traces`, and every doc then verifies `traces/run.jsonl`. Until
29 Nov a second `vigil run` into the same directory reopened the first run's SEALED trace and died with a
`SealedError` traceback -- the most likely second command a new user types. The fix keeps `run.jsonl` as
the latest run and moves the previous one aside (`run.1.jsonl`, ...), because a trace is evidence and is
never overwritten.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from vigil.cli.main import app
from vigil.trace.writer import verify_file


def test_a_second_run_into_the_same_trace_dir_keeps_both_traces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VIGIL_HOME", str(tmp_path / "home"))
    traces = tmp_path / "traces"
    runner = CliRunner()
    argv = ["run", "--repo", "fake:fx03", "--pr", "3", "--mode", "offline", "--trace-dir", str(traces)]

    first = runner.invoke(app, argv)
    assert first.exit_code == 0, first.output
    first_bytes = (traces / "run.jsonl").read_bytes()

    second = runner.invoke(app, [*argv[:-3], "replay", "--trace-dir", str(traces)])
    assert second.exit_code == 0, second.output

    assert verify_file(traces / "run.jsonl").get("ok"), "the latest run is at run.jsonl and verifies"
    kept = traces / "run.1.jsonl"
    assert kept.read_bytes() == first_bytes, "the first trace is kept byte for byte, not overwritten"
    assert verify_file(kept).get("ok")
    assert "run.1.jsonl" in second.output, "the operator is told where the previous trace went"
