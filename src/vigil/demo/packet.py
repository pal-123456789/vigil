"""Check a submission packet for the failures a judge would otherwise find first (MOD-19).

A hackathon packet is a set of files that must all exist, be non-empty, and say the things the
submission claims they say. Every one of those failures is silent: a missing file, a truncated
document, or evidence that names a commit nobody has is discovered by a judge, after the deadline,
not by the author before it. This module turns the whole packet into one list of findings, so an
author sees every problem at once instead of one per review round.

Three rules shape it.

* **A missing file is a FINDING, never an exception.** An incomplete packet is the state this exists
  for, so an empty directory must produce the full list of what is missing rather than a traceback on
  the first requirement.
* **Nothing here reads a secret.** ``.env.example`` is checked for KEY NAMES. A real ``.env`` is
  neither required nor opened: the packet a judge receives must never need one, and a checker that
  printed one would be the leak it is meant to catch.
* **The evidence commit is checked separately**, by :func:`check_evidence_matches_head`.
  :func:`check_packet` is deliberately file-only -- it shells out to nothing -- so its verdict is a
  function of the bytes in the packet and is therefore reproducible anywhere, including a machine
  with no git and the empty directory its own tests start from. A packet whose files are all present
  but whose evidence describes a different commit is a real failure, and it is reported by the second
  function; composing the two is the caller's job.

What this module does NOT do is check whether the numbers in those documents match the code. That is
`make docs-check` (`scripts/docs_check.py`), which owns the generated values; duplicating it here
would leave two places to drift.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from vigil.demo.verify_take import NOT_APPLICABLE

#: The file that ties the claims to a revision. `scripts/judge.sh` writes it at the end of every run.
EVIDENCE_VERDICT = "evidence/VERDICT.txt"

#: The commit line `scripts/judge.sh` writes: ``commit <short sha>``.
#:
#: Anchored to one line and to hex, so a hash mentioned in the middle of a sentence -- or the literal
#: ``unknown`` that judge.sh writes when git is unavailable -- cannot be mistaken for the revision the
#: evidence was produced against. That last case is a genuine failure, not a wildcard.
COMMIT_RE = re.compile(r"\bcommit[^\S\n]*:?[^\S\n]*([0-9a-fA-F]{7,40})\b")

#: Why the report lists the take-verification beats that do not apply. `verify_take.NOT_APPLICABLE`
#: records the plan beats this build cannot satisfy; a packet check that stayed silent about them
#: would let its coverage be read as broader than it is.
NOT_APPLICABLE_NOTE = (
    "The packet is a set of files; it is not the demo. `vigil demo verify-take` records the plan "
    "beats this build cannot satisfy, and they are listed here rather than passed over -- a check "
    "that says nothing about what it does not check is read as covering everything."
)


@dataclass(frozen=True)
class Requirement:
    """One file the packet must contain, and the reason a judge needs it.

    ``why`` is part of the declaration rather than a comment because it is printed. A failure that
    says only "missing" tells an author to create a file; a failure that says why a judge needs it
    tells them what to put in it.
    """

    path: str
    why: str
    #: A FLOOR, not a target. It catches the document that was half-written or truncated, not the one
    #: that is merely shorter than an author's ambition -- so it is set well below the real size.
    min_bytes: int = 1
    #: Literal, case-SENSITIVE substrings, matched as bytes against the whole file.
    #:
    #: shortcut: this is a substring search, so a phrase that wraps across a line break will not match
    #: even though a reader would say it is present. Keep assertions to a phrase that fits on a line.
    must_contain: tuple[str, ...] = ()


@dataclass(frozen=True)
class Finding:
    """One requirement's result. ``detail`` is the whole value of the report.

    A ``ok=False`` detail must name what is wrong specifically enough to act on -- which phrase is
    absent, how many bytes the file has -- because "the packet is broken" is not a finding an author
    can use.
    """

    requirement: str
    ok: bool
    detail: str


@dataclass
class PacketReport:
    """Every requirement's result, in declaration order."""

    findings: list[Finding]

    @property
    def ok(self) -> bool:
        """True only when every requirement was verified.

        ``bool(self.findings)`` is load-bearing: an empty report is a report that checked nothing, and
        a checker that passes when it verifies nothing is worse than no checker at all. That is the
        same trap ``TakeReport.keep`` guards against in ``verify_take``.
        """
        return bool(self.findings) and all(finding.ok for finding in self.findings)

    @property
    def failed(self) -> list[Finding]:
        """The failures, in declaration order, so the first one printed is the first one declared."""
        return [finding for finding in self.findings if not finding.ok]

    def render(self) -> str:
        """Markdown: one row per requirement, and exactly one verdict line.

        The verdict is a single line on purpose. A judge (or a CI job) greps for one unambiguous
        sentence rather than counting rows, and the row-level detail stays available underneath it.
        """
        passed = len(self.findings) - len(self.failed)
        lines = [
            "# Submission packet",
            "",
            "| requirement | result | what was verified |",
            "|---|---|---|",
        ]
        for finding in self.findings:
            result = "pass" if finding.ok else "**FAIL**"
            lines.append(f"| `{finding.requirement}` | {result} | {_cell(finding.detail)} |")
        verdict = "PASS" if self.ok else "FAIL"
        lines += [
            "",
            f"**Verdict: {verdict}** -- {passed}/{len(self.findings)} requirements verified.",
        ]
        if NOT_APPLICABLE:
            lines += ["", "## Claims this check does not make", "", NOT_APPLICABLE_NOTE, ""]
            lines += [f"- `{beat}` -- {NOT_APPLICABLE[beat]}" for beat in sorted(NOT_APPLICABLE)]
        return "\n".join(lines)

    def as_dict(self) -> dict[str, object]:
        """A JSON-safe view for ``--json`` callers.

        Every value is a str, bool, int, list or dict, so ``json.dumps`` cannot fail on it; the key
        order is fixed and the beat map is sorted, so two runs over the same tree produce the same
        document rather than one that merely encodes the same thing.
        """
        return {
            "ok": self.ok,
            "total": len(self.findings),
            "failed": len(self.failed),
            "findings": [
                {"requirement": f.requirement, "ok": f.ok, "detail": f.detail} for f in self.findings
            ],
            "not_applicable": {beat: NOT_APPLICABLE[beat] for beat in sorted(NOT_APPLICABLE)},
        }


def _cell(text: str) -> str:
    """One markdown table cell. A pipe or a newline in a detail would break the table it lives in."""
    return text.replace("|", "\\|").replace("\n", " ")


#: The declared packet: every file a judge is expected to receive.
#:
#: The paths are repo-relative, and the phrases are the words a reader would search for in the real
#: files -- headings and metadata, not sentences that a copy-edit would legitimately reword.
REQUIREMENTS: tuple[Requirement, ...] = (
    Requirement(
        "README.md",
        "the first file a judge opens; it has to say what the agent does and where its limits are",
        min_bytes=2000,
        must_contain=("Vigil", "make judge", "Honest limits"),
    ),
    Requirement(
        "AGENT.md",
        "the architecture, the phase list and the rule table a judge checks the build against",
        min_bytes=2000,
        must_contain=("Architecture", "Layering"),
    ),
    Requirement(
        "SAFETY.md",
        "every guardrail beside the file that enforces it; without it the safety claims are assertions",
        min_bytes=2000,
        must_contain=("Every guardrail", "kill switch"),
    ),
    Requirement(
        "EVAL.md",
        "the measured numbers, each beside the command that produced it",
        min_bytes=2000,
        must_contain=("Wilson", "ablation"),
    ),
    Requirement(
        "NEARMISS.md",
        "the defects found while building this, which is what the Near Miss track is judged on",
        min_bytes=2000,
        must_contain=("Near Miss",),
    ),
    Requirement(
        "docs/JUDGE.md",
        "the path a judge follows to reproduce the whole submission in one command",
        min_bytes=1000,
        must_contain=("make judge", "VERDICT.txt"),
    ),
    Requirement(
        "docs/demo/TAKES.md",
        "the rehearsal protocol and take log -- a demo must be planned and checked, not just recorded",
        min_bytes=500,
        must_contain=("verify-take", "fallback"),
    ),
    Requirement(
        "LICENSE",
        ".agentware.toml declares Apache-2.0, and the licence text is what makes that checkable",
        min_bytes=1000,
        must_contain=("Apache License", "Version 2.0"),
    ),
    Requirement(
        ".env.example",
        "live mode needs the KEY NAMES, and the example is the only env file this checker reads",
        min_bytes=64,
        must_contain=("ADAPTION_API_KEY", "GITHUB_TOKEN", "VIGIL_MODE"),
    ),
    Requirement(
        ".agentware.toml",
        "the submission metadata the organisers read: the track, the pitch and the licence",
        min_bytes=32,
        must_contain=("track =", "Developer Workflow"),
    ),
    Requirement(
        "Makefile",
        "the commands a judge runs; `make judge` is the judged path in one line",
        min_bytes=64,
        must_contain=("judge:", "test:"),
    ),
    Requirement(
        "pyproject.toml",
        "the dependency set and pytest configuration the reproduced numbers were produced under",
        min_bytes=128,
        must_contain=('name = "vigil"', "[tool.pytest.ini_options]"),
    ),
    Requirement(
        "fixtures/expected.json",
        "the labels behind the precision and recall claim; a stale key is a number nobody can re-derive",
        min_bytes=128,
        must_contain=("_scoring", "fx03", "fx05"),
    ),
    Requirement(
        EVIDENCE_VERDICT,
        "the raw evidence of the judge run, naming the commit it ran against",
        min_bytes=16,
        must_contain=("commit", "passes", "failures"),
    ),
)


def _check_requirement(root: Path, requirement: Requirement) -> Finding:
    """One requirement, one finding. Every failure mode here is reported, never raised.

    The order is existence, then size, then content: a file that is missing should not also be
    reported as empty, because one clear problem per requirement is what makes a report readable.
    """
    path = root / requirement.path
    try:
        # read_bytes, not read_text: the size floor is a byte count, and a literal substring search
        # over bytes cannot be tripped by an encoding the author did not intend.
        raw = path.read_bytes()
    except FileNotFoundError:
        return Finding(
            requirement.path,
            False,
            f"missing -- a judge needs it because {requirement.why}",
        )
    except OSError as exc:
        # A directory where a file is expected, a mode that forbids reading, a dangling symlink: each
        # of these is a packet failure, and each must produce a finding rather than a traceback.
        reason = exc.strerror or type(exc).__name__
        return Finding(
            requirement.path,
            False,
            f"unreadable: {reason} -- a judge needs it because {requirement.why}",
        )

    size = len(raw)
    if size < requirement.min_bytes:
        return Finding(
            requirement.path,
            False,
            f"too small: {size} bytes, needs at least {requirement.min_bytes}",
        )
    if not raw.strip():
        # A file of only whitespace passes a byte floor and still says nothing. This is the shape a
        # placeholder takes -- created so the path exists, never filled in.
        return Finding(
            requirement.path,
            False,
            f"blank: {size} bytes of whitespace -- a judge needs it because {requirement.why}",
        )

    absent = [phrase for phrase in requirement.must_contain if phrase.encode("utf-8") not in raw]
    if absent:
        missing = ", ".join(repr(phrase) for phrase in absent)
        return Finding(requirement.path, False, f"missing text (case-sensitive literal): {missing}")

    verified = ", ".join(repr(phrase) for phrase in requirement.must_contain)
    detail = f"{size:,} bytes; contains {verified}" if verified else f"{size:,} bytes; present and not blank"
    return Finding(requirement.path, True, detail)


def check_packet(root: Path) -> PacketReport:
    """Check every declared requirement under ``root``, which is the packet a judge would receive.

    Findings come back in declaration order and carry nothing about the machine that produced them --
    no timestamps, no absolute paths -- so two runs over the same tree are byte-identical. A packet
    checker whose own output varies between runs cannot be used to compare a packet against itself.
    """
    root = Path(root)
    return PacketReport(findings=[_check_requirement(root, requirement) for requirement in REQUIREMENTS])


def _same_commit(named: str, head: str) -> bool:
    """True when one revision is a prefix of the other.

    ``git rev-parse --short`` returns a LONGER abbreviation when seven characters are ambiguous, so
    an evidence file that recorded a seven-character short hash can legitimately be a prefix of what
    git prints today. Comparing for equality alone would report correct evidence as stale.
    """
    return named == head or named.startswith(head) or head.startswith(named)


def _head_commit(root: Path) -> tuple[str | None, str]:
    """The short HEAD revision, or ``(None, reason)`` when git cannot answer.

    Returning a reason instead of raising is the point. A packet is checked on machines and in
    directories where git is absent or meaningless, and "cannot check" must never be reported as "the
    evidence is wrong": a false failure here would train an author to ignore the real one.
    """
    git = shutil.which("git")
    if git is None:
        return None, "git is not installed here"
    try:
        proc = subprocess.run(  # noqa: S603 - resolved via which(); arguments are literals
            [git, "rev-parse", "--short", "HEAD"],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
    except FileNotFoundError:  # pragma: no cover - which() found it a moment ago
        return None, "git is not installed here"
    except (subprocess.SubprocessError, OSError) as exc:
        return None, f"git could not be run ({type(exc).__name__})"
    if proc.returncode != 0:
        return None, "this directory is not a git repository"
    revision = proc.stdout.strip()
    if not revision:
        return None, "git rev-parse returned nothing"
    return revision, ""


def check_evidence_matches_head(root: Path) -> Finding:
    """Does the recorded evidence describe the code the judge has?

    ``evidence/VERDICT.txt`` names the commit the judge run was made against. When that is not HEAD,
    every number in ``evidence/`` describes different code -- the packet is internally consistent and
    still misleading, which is the failure mode this function exists for.

    A missing git is explicitly NOT a failure: it returns ``ok=True`` with a detail saying the
    comparison could not be made, because an unverifiable claim is not the same as a false one and the
    packet's other requirements are what decide whether it is complete.
    """
    path = Path(root) / EVIDENCE_VERDICT
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return Finding(
            EVIDENCE_VERDICT, False, "missing -- this is the file that ties every claim to a commit"
        )
    except OSError as exc:
        reason = exc.strerror or type(exc).__name__
        return Finding(EVIDENCE_VERDICT, False, f"unreadable: {reason}")

    match = COMMIT_RE.search(text)
    if match is None:
        return Finding(
            EVIDENCE_VERDICT,
            False,
            "names no commit -- a verdict with no revision in it cannot be checked against any code",
        )
    named = match.group(1).lower()

    head, unavailable = _head_commit(Path(root))
    if head is None:
        return Finding(EVIDENCE_VERDICT, True, f"not checked: {unavailable}; the evidence names {named}")
    if _same_commit(named, head):
        return Finding(EVIDENCE_VERDICT, True, f"evidence names {named}, which is HEAD ({head})")

    # Evidence cannot name the commit that ADDS it, so the judged commit is normally an earlier one. That
    # is only acceptable when every commit since then touched NOTHING BUT evidence -- then the code that
    # was judged is the code that is here. Anything else is genuinely stale.
    #
    # Without this the check reports a false failure on every commit that includes its own evidence, which
    # is what it did: I chased this alarm three times before noticing the check was the problem.
    only_evidence, detail = _only_evidence_changed(Path(root), named)
    if only_evidence:
        return Finding(EVIDENCE_VERDICT, True, f"evidence names {named}; {detail}")

    return Finding(
        EVIDENCE_VERDICT,
        False,
        f"stale: the evidence names {named} but HEAD is {head} -- the recorded run is not this code; "
        f"re-run `make judge` at HEAD",
    )


def _only_evidence_changed(root: Path, recorded: str) -> tuple[bool, str]:
    """Whether every path changed between ``recorded`` and HEAD is evidence.

    Returns ``(True, detail)`` when the difference is evidence only, and ``(False, "")`` otherwise --
    including when git cannot answer, because an unverifiable shortcut must not be taken.
    """
    import subprocess

    try:
        # S603/S607 are suppressed deliberately: the argv is fixed with no shell and no interpolation
        # from the caller, and resolving `git` to an absolute path would break on every machine that
        # keeps it somewhere else -- which is most of them.
        result = subprocess.run(  # noqa: S603 S607
            ["git", "diff", "--name-only", f"{recorded}..HEAD"],  # noqa: S607 - see the comment above
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return False, ""
    if result.returncode != 0:
        return False, ""
    paths = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if not paths:
        return True, "nothing has changed since (the evidence commit adds no code)"
    # `tests/trap_pack/RESULTS.md` is written by the judge run too, so it is evidence even though it sits
    # with the tests. Without it here the freshness check flags staleness on every commit that includes a
    # judge run -- an alarm that fires every time is one that gets ignored.
    GENERATED = ("evidence/", "docs/EVIDENCE", "tests/trap_pack/RESULTS.md")
    if all(p.startswith(GENERATED) for p in paths):
        return (
            True,
            f"only evidence has changed since ({len(paths)} file(s)), so the judged code is this code",
        )
    return False, ""


__all__ = [
    "EVIDENCE_VERDICT",
    "REQUIREMENTS",
    "Finding",
    "PacketReport",
    "Requirement",
    "check_evidence_matches_head",
    "check_packet",
]
