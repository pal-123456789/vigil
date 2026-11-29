"""Every `vigil ...` command the code tells an operator to run must exist, with the flags it names.

`vigil kill --latch` printed "(remove with `vigil kill --clear-latch`)" -- a flag that never existed; the
command is `vigil clear-latch`. An operator following the hint during an incident gets a usage error at
exactly the moment they are trying to restore service. Found on 29 Nov while writing the runbook.

This scans every backticked `vigil <command> ...` in the source (messages, docstrings, comments) and asks
the real CLI for that command's help.
"""

from __future__ import annotations

import re
from pathlib import Path

from typer.testing import CliRunner

from vigil.cli.main import app

SRC = Path(__file__).resolve().parents[2] / "src" / "vigil"
HINT = re.compile(r"`vigil ([a-z][a-z-]*)((?: [^`\n]*)?)`")


def _help(runner: CliRunner, argv: list[str]) -> str | None:
    result = runner.invoke(app, [*argv, "--help"], env={"COLUMNS": "200", "NO_COLOR": "1", "TERM": "dumb"})
    return result.output if result.exit_code == 0 else None


def test_every_command_the_code_tells_you_to_run_exists() -> None:
    runner = CliRunner()
    problems: list[str] = []
    seen: set[str] = set()
    for path in sorted(SRC.rglob("*.py")):
        for match in HINT.finditer(path.read_text(encoding="utf-8")):
            hint = match.group(0)
            if hint in seen:
                continue
            seen.add(hint)
            command, rest = match.group(1), match.group(2).split()
            text = _help(runner, [command])
            if text is None:
                problems.append(f"{path.name}: {hint} -- there is no command {command!r}")
                continue
            # a subcommand (`vigil audit verify ...`) owns the flags that follow it
            if rest and re.fullmatch(r"[a-z][a-z-]*", rest[0]):
                sub = _help(runner, [command, rest[0]])
                if sub is not None:
                    text = sub
            for flag in re.findall(r"(?<![\w-])--[a-z][a-z-]*", " ".join(rest)):
                if flag not in text:
                    problems.append(f"{path.name}: {hint} -- {command!r} has no flag {flag}")
    assert seen, "the scan found no hints at all, so it is not scanning what it thinks"
    assert problems == [], "\n".join(problems)


ROOT = SRC.parents[1]
#: The reader-facing documents. NEARMISS.md is excluded on purpose: it is a dated log, and an entry that
#: quotes a command as it was on that day is a record, not an instruction.
DOCS = [
    *sorted(ROOT.glob("*.md")),
    *sorted((ROOT / "docs").rglob("*.md")),
]
#: `uv run vigil ...` at the start of a line inside a fenced block, or a `vigil ...` code span.
DOC_COMMAND = re.compile(
    r"(?m)^\s*(?:[A-Z_]+=\S+\s+)*uv run vigil ([a-z][a-z-]*)([^\n#]*)|`vigil ([a-z][a-z-]*)([^`\n]*)`"
)


def test_every_command_the_docs_tell_you_to_run_exists() -> None:
    runner = CliRunner()
    problems: list[str] = []
    checked = 0
    for path in DOCS:
        if path.name in {"NEARMISS.md", "CLAUDE.md", "AGENTS.md"}:
            continue
        for match in DOC_COMMAND.finditer(path.read_text(encoding="utf-8")):
            command = match.group(1) or match.group(3)
            rest = (match.group(2) if match.group(1) else match.group(4) or "").split()
            checked += 1
            text = _help(runner, [command])
            if text is None:
                problems.append(f"{path.relative_to(ROOT)}: `vigil {command}` -- no such command")
                continue
            if rest and re.fullmatch(r"[a-z][a-z-]*", rest[0]):
                sub = _help(runner, [command, rest[0]])
                if sub is not None:
                    text = sub
            for flag in re.findall(r"(?<![\w-])--[a-z][a-z-]*", " ".join(rest)):
                if flag not in text:
                    problems.append(f"{path.relative_to(ROOT)}: `vigil {command} ...` -- no flag {flag}")
    assert checked > 50, f"only {checked} documented commands found; the scan is not reading the docs"
    assert sorted(set(problems)) == [], "\n".join(sorted(set(problems)))
