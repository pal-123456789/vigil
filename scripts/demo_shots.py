"""The two demo snippets, verified. Run from the repository root:

    uv run python scripts/demo_shots.py

Both were run before being written into DEMO.md, because a demo that fails on camera is worse than
no demo. The first shows the grounding gate; the second tampers with a sealed trace and shows the
verifier catch it.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


def shot_grounding() -> None:
    """A model finding is kept only when the diff can prove it."""
    from vigil.forge.diff import build_commentable, parse_unified_diff
    from vigil.forge.fake import load_fixture
    from vigil.verify.grounding import changed_lines_for, verify_finding

    print("=" * 78)
    print("SHOT 5 - the grounding gate")
    print("=" * 78)
    fx = load_fixture("fx03")
    files = parse_unified_diff(fx.diff)
    index = build_commentable(files)
    changed = changed_lines_for(type("P", (), {"files": files})())

    # Take a real added line to quote, so the "kept" case is genuinely in the diff.
    quote, line_no = "", 0
    for fd in files:
        for hunk in fd.hunks:
            for line in hunk.lines:
                if line.kind == "add" and len(line.text) > 20:
                    quote, line_no = line.text, line.new_no or 0
                    break
            if quote:
                break
        if quote:
            break

    print(f"  quoting a real added line at RIGHT line {line_no}:")
    print(f"    {quote.strip()[:70]!r}")
    print()

    def check(label: str, q: str, line: int, path: str = "src/app/users.py") -> None:
        finding = type(
            "F", (), {"source": "llm", "path": path, "line": line, "side": "RIGHT", "evidence_quote": q}
        )()
        verdict = verify_finding(finding, index, changed_lines=changed)
        mark = "KEPT    " if verdict.grounded else f"REJECTED ({verdict.reason})"
        print(f"  {label:<30} -> {mark}")

    check("a quote that IS in the diff", quote, line_no)
    check("an INVENTED quote", "if user.role == 'admin': os.system(cmd)", line_no)
    check("a line not in the diff", quote, 9999)
    check("a file not in the diff", quote, line_no, path="src/other.py")
    check("no quote at all", "", line_no)
    print()


def shot_tamper() -> int:
    """One changed byte in a sealed trace is detectable."""
    print("=" * 78)
    print("SHOT 7 - the audit trail")
    print("=" * 78)
    work = Path(tempfile.mkdtemp(prefix="vigil-demo-"))
    subprocess.run(  # noqa: S603 - fixed argv, no shell
        [
            sys.executable,
            "-m",
            "vigil.cli",
            "run",
            "--repo",
            "fake:fx03",
            "--pr",
            "3",
            "--mode",
            "replay",
            "--trace-dir",
            str(work),
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
    )
    trace = work / "run.jsonl"
    if not trace.exists():
        print("  could not produce a trace; run `vigil run` first")
        return 1

    print("  pristine trace:")
    good = subprocess.run(  # noqa: S603 - fixed argv, no shell
        [sys.executable, "-m", "vigil.cli", "audit", "verify", str(trace)],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    for line in (good.stdout or "").splitlines():
        print(f"    {line}")

    # Change a field that IS hashed. Changing a byte in a field that is not hashed would prove
    # nothing -- which is exactly the mistake the first version of this demo made.
    lines = trace.read_text().splitlines()
    target = work / "tampered.jsonl"
    for i, raw in enumerate(lines):
        obj = json.loads(raw)
        if obj.get("phase"):
            print(f"\n  changing event {i + 1} ({obj.get('kind')}): phase {obj.get('phase')!r} -> 'TAMPERED'")
            obj["phase"] = "TAMPERED"
            lines[i] = json.dumps(obj, sort_keys=True, separators=(",", ":"))
            break
    target.write_text("\n".join(lines) + "\n")

    print("\n  tampered trace:")
    bad = subprocess.run(  # noqa: S603 - fixed argv, no shell
        [sys.executable, "-m", "vigil.cli", "audit", "verify", str(target)],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    for line in (bad.stdout or "").splitlines():
        print(f"    {line}")
    print(f"  exit code: {bad.returncode}  (non-zero means the break was caught)")
    print()
    return 0 if bad.returncode != 0 else 1


def main() -> int:
    shot_grounding()
    return shot_tamper()


if __name__ == "__main__":
    raise SystemExit(main())
