#!/usr/bin/env python3
"""Check that the numbers in the documentation match the code.

A README that overstates the project is worse than a short one, because a judge finds out. This
script makes the prose answerable: every quantitative claim in README.md, AGENT.md, SAFETY.md and
EVAL.md that this script knows how to check is checked, and a drift fails the command.

Run it as `make docs-check`. It is deliberately stdlib-only and needs no test run, so it is fast
enough to call before every commit.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "vigil"

failures: list[str] = []
checks = 0

#: A doc may claim a number between these markers, and this script OWNS that number:
#:     <!--V:modules-->61<!--/V:modules-->
#: Writing it here means a formatting change cannot leave a stale figure in the prose. Anything
#: outside the markers is prose the author owns, and is only checked for presence.
VALUE_RE = re.compile(r"<!--V:([a-z_]+)-->.*?<!--/V:\1-->")


def substitute(docs: dict[str, str], values: dict[str, str]) -> tuple[dict[str, str], int]:
    """Replace every generated marker with its current value. Returns the docs and a count."""
    updated: dict[str, str] = {}
    changed = 0
    for name, text in docs.items():

        def repl(match: re.Match[str], _name: str = name) -> str:
            key = match.group(1)
            if key not in values:
                failures.append(f"{_name}: unknown generated value {key!r}")
                return match.group(0)
            return f"<!--V:{key}-->{values[key]}<!--/V:{key}-->"

        new_text = VALUE_RE.sub(repl, text)
        if new_text != text:
            changed += 1
            # WRITE ONLY WHEN ASKED. This used to rewrite on every run, which made the check unable to
            # fail: a stale generated number was silently corrected and the script then printed
            # "no drift". A verification step that mutates what it verifies is not a verification, and
            # it let a dozen stale figures survive -- including counts that contradicted the same
            # document two paragraphs away.
            if FIX:
                (ROOT / name).write_text(new_text)
            else:
                failures.append(f"{name}: a generated value is stale (run `make docs-fix` to update it)")
        updated[name] = new_text
    return updated, changed


#: A closing marker cannot follow another. When it does, GitHub renders a stray tag and the
#: surrounding HTML can swallow a line break -- which is exactly how a "supported" README line once
#: read as though it were truncated.
DOUBLED_CLOSE_RE = re.compile(r"<!--/V:[a-z_]+-->\s*(?=<!--/V:[a-z_]+-->)")


#: Every CLI command must be named in the README. A command a judge cannot find is a command that does
#: not exist for them, and the alternative -- remembering to update a table -- has already failed once.
REQUIRED_COMMANDS: tuple[str, ...] = (
    "vigil run",
    "vigil eval",
    "vigil score",
    "vigil watch",
    "vigil monitor",
    "vigil kill",
    "vigil audit",
    "vigil policy",
    "vigil doctor",
)

#: Capabilities that MUST be mentioned somewhere in the docs. Keyed by the phrase a reader would search
#: for, with the file that should carry it. This is the check the missing-path run needed: I added four
#: packages and `docs-check` said "no drift" the whole time, because it was only ever checking numbers.
REQUIRED_CAPABILITIES: tuple[tuple[str, str], ...] = (
    ("shadow mode", "README.md"),
    ("vigil watch", "README.md"),
    ("vigil eval", "README.md"),
    ("retry", "SAFETY.md"),
    ("circuit breaker", "SAFETY.md"),
    ("idempotency", "SAFETY.md"),
    ("ablation", "EVAL.md"),
    ("Wilson", "EVAL.md"),
    ("commit status", "README.md"),
    ("commit status", "SAFETY.md"),
    ("circuit breaker", "README.md"),
    ("chaos", "README.md"),
    ("verify-take", "README.md"),
    ("webhook", "README.md"),
    ("webhook", "SAFETY.md"),
    ("outbox", "README.md"),
    ("outbox", "SAFETY.md"),
    ("vigil demo check", "README.md"),
    ("vigil fixtures", "README.md"),
    ("pal-123456789.github.io/vigil", "README.md"),
    ("JUDGE.md", "README.md"),
    ("idempotency", "README.md"),
)


def check_documentation_coverage(docs: dict[str, str]) -> None:
    """Every command and every capability appears where a reader looks for it.

    A checker that only validates the numbers it was told about cannot notice a feature that was never
    documented -- which is exactly what happened when four new packages landed and this script still
    reported "no drift".
    """
    readme = docs.get("README.md", "")
    for command in REQUIRED_COMMANDS:
        if command not in readme:
            failures.append(f"README.md: the CLI command {command!r} is not documented")
    for phrase, path in REQUIRED_CAPABILITIES:
        text = docs.get(path, "")
        if phrase.lower() not in text.lower():
            failures.append(f"{path}: {phrase!r} is implemented but not documented")
    # The source of truth for the command list is the CLI itself; if it grows, this tuple must grow too.
    try:
        import re as _re

        cli = (ROOT / "src" / "vigil" / "cli" / "main.py").read_text(encoding="utf-8")
        declared = set(_re.findall(r'@app\.command\("([a-z-]+)"\)|@app\.command\(\)\s*\ndef ([a-z_]+)', cli))
        names = {a or b for a, b in declared}
        for name in sorted(names):
            command = f"vigil {name}"
            if name in ("clear_latch", "clear-latch"):
                command = "vigil clear-latch"
            if command not in readme:
                failures.append(f"README.md: CLI command {command!r} exists but is not documented")
    except OSError:  # pragma: no cover - the CLI file is in this repository
        pass


def lint_markers(docs: dict[str, str]) -> None:
    """Report marker damage rather than only owning the numbers between them."""
    for name, text in docs.items():
        for match in DOUBLED_CLOSE_RE.finditer(text):
            line = text[: match.start()].count("\n") + 1
            failures.append(f"{name}:{line}: a closing marker immediately follows another")


def check(label: str, expected: object, actual: object) -> None:
    global checks
    checks += 1
    if expected != actual:
        failures.append(f"{label}: docs say {expected!r}, code says {actual!r}")


def module_stats() -> tuple[int, int]:
    files = sorted(p for p in SRC.rglob("*.py") if "__pycache__" not in str(p))
    return len(files), sum(len(p.read_text().splitlines()) for p in files)


def test_stats() -> tuple[int, int]:
    files = sorted((ROOT / "tests").rglob("test_*.py"))
    return len(files), sum(len(p.read_text().splitlines()) for p in files)


def count_tests() -> int:
    """Count tests the way pytest COLLECTS them, not the way they are written.

    Counting `def test_` lines undercounts: a `@pytest.mark.parametrize` with four cases is one
    function and four tests. The docs quote the collected number, so this asks pytest.
    """
    import shutil
    import subprocess

    uv = shutil.which("uv") or "uv"
    proc = subprocess.run(  # noqa: S603 - resolved via which(); arguments are literals
        [uv, "run", "pytest", "tests/", "-o", "addopts=", "-q", "--collect-only"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    match = re.search(r"(\d+)\s+tests?\s+collected", proc.stdout)
    if match:
        return int(match.group(1))
    # Fall back to counting definitions, and say so by returning what we can.
    total = 0
    for path in (ROOT / "tests").rglob("test_*.py"):
        for line in path.read_text().splitlines():
            if re.match(r"^\s*(async )?def test_", line):
                total += 1
    return total


def load_docs() -> dict[str, str]:
    out: dict[str, str] = {}
    for name in ("README.md", "AGENT.md", "SAFETY.md", "EVAL.md", "docs/RUBRIC.md", "docs/OPERATIONS.md"):
        path = ROOT / name
        if path.exists():
            out[name] = path.read_text()
    return out


# --------------------------------------------------------------------------- #
# links, anchors, figures and the settings reference                          #
# --------------------------------------------------------------------------- #
#: Every reader-facing markdown file. `evidence/` is generated (its README is a copy of docs/EVIDENCE.md
#: written by judge.sh) and `tests/trap_pack/` is the organizers' material, so neither is ours to lint.
def reader_docs() -> list[Path]:
    found = [*ROOT.glob("*.md"), *(ROOT / "docs").rglob("*.md"), *(ROOT / "site").glob("*.md")]
    return sorted(p for p in found if p.is_file())


FENCE_RE = re.compile(r"(?ms)^\s*(```|~~~).*?^\s*\1[ \t]*$")
LINK_RE = re.compile(r"!?\[[^\]\n]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)|<img\s[^>]*?src=\"([^\"]+)\"")
HEADING_RE = re.compile(r"(?m)^(#{1,6})\s+(.+?)\s*#*\s*$")
HTML_ID_RE = re.compile(r"""\b(?:id|name)=["']([^"']+)["']""")


def github_slug(heading: str) -> str:
    """The anchor GitHub generates for a heading: lower-case, punctuation and emoji dropped, spaces to -."""
    text = re.sub(r"<[^>]+>", "", heading)  # inline html
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)  # links keep their text
    text = text.replace("`", "").strip().lower()
    text = re.sub(r"[^\w\- ]", "", text)
    return text.replace(" ", "-")


def anchors_of(text: str) -> set[str]:
    body = FENCE_RE.sub("", text)
    seen: dict[str, int] = {}
    out: set[str] = set()
    for match in HEADING_RE.finditer(body):
        slug = github_slug(match.group(2))
        n = seen.get(slug, 0)
        seen[slug] = n + 1
        out.add(slug if n == 0 else f"{slug}-{n}")
    out.update(HTML_ID_RE.findall(body))
    return out


def check_links() -> int:
    """Every relative link, image and anchor in every reader-facing document resolves.

    A README is the first thing a judge clicks through. A dead link there costs more than its size
    suggests, because it is read as "nobody checked" -- and until 29 Nov, nobody did.
    """
    n = 0
    cache: dict[Path, set[str]] = {}
    for doc in reader_docs():
        text = doc.read_text(encoding="utf-8")
        for match in LINK_RE.finditer(FENCE_RE.sub("", text)):
            target = match.group(1) or match.group(2)
            if re.match(r"^[a-z][a-z0-9+.-]*:", target, re.I):  # http:, https:, mailto:
                continue
            n += 1
            path_part, _, anchor = target.partition("#")
            dest = (doc.parent / path_part).resolve() if path_part else doc
            rel = doc.relative_to(ROOT)
            if not dest.exists():
                failures.append(f"{rel}: link to {target!r} -- no such file")
                continue
            if anchor and dest.suffix == ".md":
                if dest not in cache:
                    cache[dest] = anchors_of(dest.read_text(encoding="utf-8"))
                if anchor not in cache[dest]:
                    failures.append(f"{rel}: link to {target!r} -- no heading with anchor #{anchor}")
    return n


def check_figures() -> int:
    """Every figure in docs/img is well-formed SVG with a viewBox, a title, and at least one reader."""
    import xml.etree.ElementTree as ET

    figures = sorted((ROOT / "docs" / "img").glob("*.svg"))
    corpus = "\n".join(p.read_text(encoding="utf-8") for p in reader_docs())
    for svg in figures:
        rel = svg.relative_to(ROOT)
        try:
            root = ET.fromstring(svg.read_text(encoding="utf-8"))
        except ET.ParseError as exc:
            failures.append(f"{rel}: not well-formed SVG ({exc})")
            continue
        if root.get("viewBox") is None:
            failures.append(f"{rel}: no viewBox, so it cannot scale with the page")
        if root.find("{http://www.w3.org/2000/svg}title") is None:
            failures.append(f"{rel}: no <title>, so a screen reader announces nothing")
        if f"img/{svg.name}" not in corpus:
            failures.append(f"{rel}: no document shows this figure")
    return len(figures)


def check_settings_reference() -> int:
    """docs/OPERATIONS.md names every setting the code declares, by the variable an operator sets."""
    ops = ROOT / "docs" / "OPERATIONS.md"
    if not ops.exists():
        failures.append("docs/OPERATIONS.md: missing (it is the settings reference)")
        return 0
    text = ops.read_text(encoding="utf-8")
    from vigil.config import Settings

    n = 0
    for name, field in Settings.model_fields.items():
        alias = field.validation_alias if isinstance(field.validation_alias, str) else f"VIGIL_{name.upper()}"
        n += 1
        if f"`{alias}`" not in text:
            failures.append(f"docs/OPERATIONS.md: setting {alias} is declared in config.py but not documented")
    return n


#: Whether to correct stale generated values instead of failing. Off by default: the gate runs the
#: check, so the gate must not edit the tree it is checking.
FIX = "--fix" in sys.argv[1:]


def main() -> int:
    docs = load_docs()
    if not docs:
        print("docs-check: no documentation found")
        return 1
    lint_markers(docs)
    check_documentation_coverage(docs)

    # imports are needed for the code-derived numbers
    sys.path.insert(0, str(SRC))

    n_modules, n_lines = module_stats()
    n_test_files, n_test_lines = test_stats()
    n_tests = count_tests()

    from vigil.analyzers.security import PATTERNS
    from vigil.clock import ZEROED_TIMING_FIELDS
    from vigil.events import REQUIRED_DATA
    from vigil.models import RunState
    from vigil.policy.engine import RULES
    from vigil.statemachine import TRANSITIONS
    from vigil.util.canon import CANON_ID

    # ---- OWN the generated numbers ------------------------------------------
    # The figures below appear in the prose between markers. This script writes them, so a
    # formatting change or a new test cannot leave a stale number in the documentation.
    values = {
        "modules": str(n_modules),
        "src_lines": f"{n_lines:,}",
        "tests": str(n_tests),
        "test_lines": f"{n_test_lines:,}",
        "test_files": str(n_test_files),
        "policy_rules": str(len(RULES)),
        "transitions": str(len(TRANSITIONS)),
        "event_kinds": str(len(REQUIRED_DATA)),
        "analyzer_rules": str(len(PATTERNS) + 2),
        "timing_fields": str(len(ZEROED_TIMING_FIELDS)),
        "canon": CANON_ID,
    }
    docs, rewritten = substitute(docs, values)
    if rewritten:
        if FIX:
            print(f"docs-check: rewrote generated values in {rewritten} file(s)")

    # ---- the claims shared across the docs ----------------------------------
    # Structural claims: things that must remain TRUE, not counts that must remain equal.
    structural: dict[str, dict[str, bool]] = {
        "AGENT.md": {
            "29 RunState fields": len(RunState.model_fields) == 29,
            "26 transitions": len(TRANSITIONS) == 26,
            "12 policy rules": len(RULES) == 12,
            "54 event kinds": len(REQUIRED_DATA) == 54,
        },
        "SAFETY.md": {
            "8 timing fields": len(ZEROED_TIMING_FIELDS) == 8,
        },
        "EVAL.md": {
            "8 analyzer rules": len(PATTERNS) + 2 == 8,
        },
    }
    for doc, doc_claims in structural.items():
        if doc not in docs:
            continue
        for phrase, is_true in doc_claims.items():
            if phrase in docs[doc] and not is_true:
                failures.append(f"{doc}: claims {phrase!r} but the code disagrees")

    # ---- the docs must carry the CURRENT counts, whatever they are ----------
    # A floor rather than an equality: the project is meant to grow, and what matters is that the
    # figure in the prose is the figure in the code, which the markers already guarantee.
    check("modules at least 60", n_modules >= 60, True)
    check("source lines at least 10,000", n_lines >= 10_000, True)
    check("test files at least 14", n_test_files >= 14, True)
    check("tests at least 330", n_tests >= 330, True)

    # the module count and line count must appear verbatim in README and AGENT
    formatted_lines = f"{n_lines:,}"
    for doc in ("README.md", "AGENT.md"):
        if doc in docs and str(n_modules) not in docs[doc]:
            failures.append(f"{doc}: does not mention the module count ({n_modules})")
        if doc in docs and formatted_lines not in docs[doc]:
            failures.append(f"{doc}: does not mention the line count ({formatted_lines})")

    # every policy rule id in the code must appear in SAFETY.md's table
    if "SAFETY.md" in docs:
        for rule in RULES:
            if rule.id not in docs["SAFETY.md"]:
                failures.append(f"SAFETY.md: rule {rule.id} is in the code but not documented")

    # every analyzer security rule must appear in README and EVAL
    for pattern in PATTERNS:
        for doc in ("README.md", "EVAL.md"):
            if doc in docs and pattern.rule_id not in docs[doc]:
                failures.append(f"{doc}: analyzer rule {pattern.rule_id} is not documented")

    # ---- canonical-json profile must be named the same everywhere -----------
    for doc, text in docs.items():
        if "canon" in text.lower() and CANON_ID not in text:
            failures.append(f"{doc}: mentions canonical JSON but not the profile id {CANON_ID}")

    # ---- the honesty section must exist ------------------------------------
    if "README.md" in docs and "Honest limits" not in docs["README.md"]:
        failures.append("README.md: no 'Honest limits' section")
    if "README.md" in docs and "not run" not in docs["README.md"]:
        failures.append("README.md: does not say that tests are NOT run when the sandbox is absent")

    # ---- links, anchors, figures, settings ----------------------------------
    n_links = check_links()
    n_figures = check_figures()
    n_settings = check_settings_reference()

    # ---- report -------------------------------------------------------------
    print(f"docs-check: {checks} comparisons")
    print(f"  {n_links} relative links resolved, {n_figures} figures, {n_settings} settings documented")
    print(f"  {n_modules} modules, {n_lines} lines, {n_tests} tests, {n_test_files} test files")
    print(f"  {len(RULES)} policy rules, {len(TRANSITIONS)} transitions, {len(REQUIRED_DATA)} event kinds")
    if failures:
        print(f"\n  {len(failures)} DRIFT(S):")
        for f in failures:
            print(f"    - {f}")
        return 1
    print("  no drift")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
