#!/usr/bin/env python3
"""Verify every fixture's labels against what the agent actually detects.

A labelled corpus is only evidence if the labels are TRUE. For every fixture this checks that each
expected item names a line that is genuinely an ADDED line in the diff, and that the deterministic
analyzers genuinely report something there -- and that a fixture declared clean produces nothing.

WHY THIS EXISTS. Growing the corpus by hand invites one specific failure: a fixture is added with a label
whose line is off by one, or whose rule id is a plausible invention. The evaluation then scores against a
fiction and scores badly in a way that looks like an agent problem. This turns that into a build error.

It verifies against the OFFLINE PIPELINE, not against a hand-built context, because the pipeline is what
the evaluation scores. A check that calls the analyzers differently from the way production calls them
can pass while production fails.

Exit 1 if any label is wrong. Run with `make fixtures-check`.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from vigil.eval.collect import observe  # noqa: E402
from vigil.eval.score import load_expected  # noqa: E402
from vigil.forge.diff import parse_unified_diff  # noqa: E402
from vigil.forge.fake import load_fixture  # noqa: E402


def _added_lines(name: str) -> set[tuple[str, int]]:
    """The ``(path, line)`` anchors a finding is allowed to occupy: the ADDED lines of the diff."""
    fixture = load_fixture(name)
    added: set[tuple[str, int]] = set()
    # A FileDiff holds HUNKS, and a hunk holds lines. My first version looked for `file.lines`, found
    # nothing, and reported every label as unanchorable -- a checker that fails everything is as useless
    # as one that passes everything, and looks like a broken corpus rather than a broken checker.
    for file in parse_unified_diff(fixture.diff):
        for hunk in getattr(file, "hunks", []) or []:
            for line in getattr(hunk, "lines", []) or []:
                if getattr(line, "kind", "") == "add" and line.new_no:
                    added.add((str(file.path), int(line.new_no)))
    return added


def main() -> int:
    catalogue = load_expected()
    if not catalogue:
        print("  no fixtures to check")
        return 0

    problems: list[str] = []
    checked = 0

    for name in sorted(catalogue):
        entry = catalogue[name]
        expected = list(entry.get("expect") or [])
        try:
            added = _added_lines(name)
            observed = observe(
                fixture=name,
                selector=str(entry.get("selector") or f"fake:{name}"),
                pr=int(entry.get("pr", 1)),
                repo=str(entry.get("repo") or f"fake/{name}"),
                mode="offline",
            )
        except Exception as exc:  # noqa: BLE001 - a broken fixture is what is being reported
            problems.append(f"{name}: could not run the pipeline: {type(exc).__name__}: {exc}")
            continue

        checked += 1
        if observed.error:
            problems.append(f"{name}: the pipeline errored: {observed.error}")
            continue

        detected = [(rid, path, line) for rid, path, line, _src in observed.findings]
        detected_keys = {(p, ln) for _r, p, ln in detected}
        detected_rules = {r for r, _p, _l in detected}

        if not expected:
            if detected:
                problems.append(
                    f"{name}: declared CLEAN but offline mode produced {len(detected)}: "
                    + ", ".join(f"{r}@{p}:{ln}" for r, p, ln in detected[:5])
                )
            continue

        for item in expected:
            path = str(item.get("path", ""))
            line = int(item.get("line", 0) or 0)
            rule = str(item.get("rule_id", "") or "")
            where = f"{name}/{item.get('id', '?')}"
            if (path, line) not in added:
                problems.append(
                    f"{where}: {path}:{line} is not an ADDED line in this diff, so no finding could "
                    f"anchor there (added lines: {sorted(added)[:6]})"
                )
                continue
            if rule and rule not in detected_rules:
                problems.append(
                    f"{where}: rule {rule!r} never fires; detected rules: {sorted(detected_rules) or 'none'}"
                )
            elif (path, line) not in detected_keys:
                problems.append(
                    f"{where}: nothing detected at {path}:{line}; detected: "
                    f"{sorted(detected_keys) or 'none'}"
                )

    print(f"  checked {checked} fixture(s) against their labels")
    if problems:
        print(f"\n  {len(problems)} PROBLEM(S):")
        for problem in problems:
            print(f"    - {problem}")
        return 1
    print("  every label names an added line where a rule actually fires")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
