#!/usr/bin/env python3
"""The published site must not claim anything the code has stopped doing.

WHY THIS EXISTS. Five false claims were found on the showcase page in one session, and every one was the
same defect: prose describing code that had moved. They are invisible to `docs_check.py`, which compares
markdown structure, and invisible to the test suite, which never reads HTML.

  * the audit-trail panel said `vigil audit verify` misses an event appended after the seal -- fixed, so the
    claim was wrong, and the page's own fourth button would have contradicted it;
  * the SAME claim survived in the Limits section, four screens further down, because fixing one instance is
    not fixing the claim;
  * the docs said the head hash is published in the review body; it is the run id;
  * the review panel rendered a literal `### What was not checked` as prose;
  * the README said the sandbox was not implemented after it was.

A blacklist is a blunt instrument and it is the right one here. Every entry is a sentence that WAS true,
that the page carried, and that a reader could have acted on. If one comes back, the build fails.

The positive list matters as much: it is not enough for a false claim to be absent, the corrected
statement has to be present, or "fixing" a paragraph could silently delete the finding instead.

Run: `uv run python scripts/check_site_claims.py`
"""

from __future__ import annotations

import pathlib

SITE = pathlib.Path(__file__).resolve().parents[1] / "site"
PAGES = {p.name: p.read_text(encoding="utf-8") for p in sorted(SITE.glob("*.html"))}
ALL = "\n".join(PAGES.values())

# --------------------------------------------------------------------------- #
# sentences that were true once, shipped, and are not true now
# --------------------------------------------------------------------------- #
FORBIDDEN = [
    (
        "still prints <code>OK ... events 58</code>",
        "the CLI now prints BROKEN for an event appended after the seal, and exits 1",
    ),
    (
        "is not caught by <code>audit verify</code>",
        "verify_file compares the seal's position, n_events and signature; it catches this",
    ),
    (
        "head hash is published in the review body",
        "the review body carries the run id (`<!-- vigil:run=... -->`), not the chain head",
    ),
    (
        "### What was not checked",
        "a literal markdown heading was rendering as body text; it is an <h4> now",
    ),
    (
        "sandbox is not implemented",
        "the sandbox exists, with docker flags and a resource cap",
    ),
    (
        "R-CANARY",
        "there is no such rule; the trap pack is screened by the input screen, not a policy rule",
    ),
    (
        "Trap Pack runner** is not built",
        "scripts/trap_pack_run.py exists and `make judge` screens all twenty cases",
    ),
    # 29 Nov: true until that day, false after it.
    (
        "no live GitHub connection anywhere",
        "forge/github.py reviews real pull requests; it is only the JUDGED path that stays on fixtures",
    ),
    (
        "holds six tools",
        "the registry holds seven: four reads plus stage_review, submit_review and discard_review",
    ),
    (
        "is not persisted, so a restart re-reviews",
        "durable runs (always on for the watcher and the webhook) refuse a head already on record",
    ),
    (
        "no code path sets it to true",
        "ANALYZE marks every model finding the gate kept as grounded: true",
    ),
    (
        "does not include the name",
        "check_run is declared in ChainedKind with its required fields",
    ),
    (
        "recorded the consequence,",
        "the CI read was denied by a bug, not by design; it is allowed now and the page says so",
    ),
    (
        "there is no resume command yet",
        "`vigil resume` exists and is tested (crash, finished write, in-doubt write)",
    ),
    ("settings are reserved", "no setting is unread: 29 wired, 22 removed, and a test keeps it at zero"),
    (
        "has not posted a review to a real repository",
        "the product path takes a token; the judge path stays offline",
    ),
]

# --------------------------------------------------------------------------- #
# the corrected statement must actually be there
# --------------------------------------------------------------------------- #
REQUIRED = [
    # If a correction is ever "fixed" by deleting the paragraph, these go with it and the build fails. The
    # point is that a corrected finding must stay visible: a page that drops a bug it once advertised is
    # harder to trust than one that shows the fix.
    ("event after the seal", "the page states what the seal check now does"),
    ("used to go unnoticed", "the page keeps the finding it corrected, rather than deleting it"),
    ("discard_review", "the page shows how a kill withdraws what it staged"),
    ("psf/requests", "the page shows the real-pull-request run, with its real output"),
    ("used to record", "the grounded-field finding stays visible as a corrected one"),
    ("it was a bug", "the CI-denial correction stays visible on the page"),
]


def main() -> int:
    failures: list[str] = []
    checks = 0

    for phrase, why in FORBIDDEN:
        checks += 1
        for name, body in PAGES.items():
            if phrase in body:
                failures.append(
                    f"{name}: claims something that is no longer true -> {phrase!r}\n    why it is wrong: {why}"
                )

    for phrase, why in REQUIRED:
        checks += 1
        if phrase not in ALL:
            failures.append(f"no page states {phrase!r} ({why})")

    print(f"site claims: {checks} comparison(s) across {len(PAGES)} page(s)")
    if failures:
        print()
        for failure in failures:
            print(f"  DRIFT  {failure}")
        print()
        print("Fix the page, or fix the code and then the page. Do not delete the finding to make this pass.")
        return 1
    print("  no stale claim, and every corrected statement is present")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
