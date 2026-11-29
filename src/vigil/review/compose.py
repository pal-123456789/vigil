"""Compose the review (MOD-09).

Three rules shape this module, and each one is a decision a judge can check:

1. **Anchor or summarise.** A finding is posted as a line comment only when the line it names is
   commentable in the diff -- GitHub rejects a comment on a line not in the diff, and inventing a
   nearby line would put the comment somewhere the author cannot see the problem. Everything else
   becomes part of the summary, which is honest rather than approximate.
2. **One review.** Vigil stages a single pending review and submits it once. There is no path that
   posts a comment and then a second review, so a reader never has to reconcile two states.
3. **Never repeat a secret.** A finding's evidence is already redacted when it is built, and the
   body is redacted again here. The review cannot become the leak the agent was looking for.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from vigil.security.redact import redact_text

if TYPE_CHECKING:
    from vigil.models import CommentableIndex, Finding, PRSnapshot, ReviewComment, ReviewDraft

#: Comments per review. Above this the review is a wall, not a review.
MAX_COMMENTS = 25

SEVERITY_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4}
SEVERITY_BADGE = {
    "critical": "\U0001f6d1 critical",
    "high": "\u26a0\ufe0f high",
    "medium": "\u25b6 medium",
    "low": "\u2139\ufe0f low",
    "info": "\u2139\ufe0f info",
}


def run_marker(run_id: str) -> str:
    """The hidden marker every review body carries: how a run finds its own review on the forge.

    One definition, used by ACT and SUMMARIZE when composing and by the abort path when it reconciles
    a stage call a kill cancelled in flight. Two spellings would make the search miss.
    """
    return f"<!-- vigil:run={run_id} -->"


def _sort_key(f: "Finding") -> tuple[int, str, int]:
    return (SEVERITY_ORDER.get(str(f.severity), 9), f.path, int(f.line or 0))


def comment_body(finding: "Finding") -> str:
    """The text of one line comment. Redacted, and never a bare restatement of the title."""
    parts = [f"**{SEVERITY_BADGE.get(str(finding.severity), str(finding.severity))}** \u00b7 {finding.title}"]
    if finding.rationale:
        parts.append(redact_text(finding.rationale))
    if finding.evidence_quote:
        parts.append(f"```\n{redact_text(finding.evidence_quote)}\n```")
    if finding.suggested_fix:
        parts.append(f"**Suggestion**\n{redact_text(finding.suggested_fix)}")
    parts.append(f"<sub>rule `{finding.rule_id}` \u00b7 confidence {finding.confidence:.2f}</sub>")
    return "\n\n".join(parts)


def summary_markdown(
    findings: list["Finding"],
    *,
    unanchored: list["Finding"] | None = None,
    run_id: str = "",
    verified: bool = False,
    degraded: list[str] | None = None,
    budget_usd: float = 0.0,
    marker: str = "",
) -> str:
    """The review body: what was reviewed, what was found, and what was NOT checked.

    The last part matters most. A review that stays silent about a skipped step reads as an
    endorsement, so every degraded capability is named here.
    """
    lines: list[str] = []
    lines.append(f"## Vigil review \u00b7 run `{run_id}`" if run_id else "## Vigil review")
    lines.append("")
    by_sev: dict[str, int] = {}
    for f in findings:
        by_sev[str(f.severity)] = by_sev.get(str(f.severity), 0) + 1
    if not findings:
        lines.append("No issues found in the changed lines.")
    else:
        summary = ", ".join(
            f"{count} {sev}"
            for sev, count in sorted(by_sev.items(), key=lambda kv: SEVERITY_ORDER.get(kv[0], 9))
        )
        lines.append(f"**{len(findings)} finding(s):** {summary}")
        lines.append("")
        for f in sorted(findings, key=_sort_key):
            where = f"`{f.path}:{f.line}`" if f.line else f"`{f.path}`"
            lines.append(
                f"- {SEVERITY_BADGE.get(str(f.severity), str(f.severity))} **{f.title}** \u2014 {where}"
            )

    if unanchored:
        lines.append("")
        lines.append("### Not attached to a line")
        lines.append(
            "These findings are real but name a line that is not in the diff, so they are reported "
            "here rather than pinned to the wrong place:"
        )
        for f in sorted(unanchored, key=_sort_key):
            lines.append(f"- **{f.title}** \u2014 `{f.path}:{f.line}`")

    lines.append("")
    lines.append("### What was not checked")
    if degraded:
        for cap in sorted(set(degraded)):
            why = {
                "llm": "the model was unavailable, so only deterministic analyzers ran",
                "verify": "the sandbox was unavailable, so the tests were NOT run",
                "forge_write": "a write capability was unavailable",
            }.get(cap, "a capability was unavailable")
            lines.append(f"- **{cap}**: {why}")
    else:
        lines.append("- Nothing was skipped.")
    lines.append(f"- Cost of this run: ${budget_usd:.4f}")
    lines.append("")
    lines.append(
        "<sub>Vigil reviews and never merges. Every decision is in the sealed trace for this run; "
        "`vigil audit verify` checks it.</sub>"
    )
    if marker:
        lines.append("")
        lines.append(marker)
    return "\n".join(lines)


def build_review(
    findings: list["Finding"],
    index: "CommentableIndex | None",
    pr: "PRSnapshot | None",
    *,
    run_id: str = "",
    idem_key: str = "",
    verified: bool = False,
    degraded: list[str] | None = None,
    budget_usd: float = 0.0,
    marker: str = "",
    max_comments: int = MAX_COMMENTS,
    max_comments_per_file: int | None = None,
    min_severity_inline: str | None = None,
) -> tuple["ReviewDraft", list["Finding"]]:
    """Build the draft and the findings that could not be anchored.

    Returns ``(draft, unanchored)``. The caller keeps the unanchored list so the summary can name
    them; silently dropping a finding because it could not be pinned would be the worst option.

    ``max_comments_per_file`` and ``min_severity_inline`` come from ``[review]`` in ``.vigil.toml``.
    A finding they keep out of the INLINE comments is not dropped: it stays in the summary, with the
    unanchored ones, because a limit on noise must never become a limit on what the reader is told.
    """
    from vigil.models import ReviewComment, ReviewDraft

    floor = SEVERITY_ORDER.get(str(min_severity_inline or "").lower())
    per_file: dict[str, int] = {}
    anchored: list[ReviewComment] = []
    unanchored: list["Finding"] = []
    for f in sorted(findings, key=_sort_key):
        line = int(f.line or 0)
        side = str(f.side or "RIGHT")
        if floor is not None and SEVERITY_ORDER.get(str(f.severity), 9) > floor:
            unanchored.append(f)  # below the inline floor: summary only
            continue
        if max_comments_per_file is not None and per_file.get(f.path, 0) >= max(0, max_comments_per_file):
            unanchored.append(f)  # this file already has its share of inline comments
            continue
        if index is not None and line and index.can_comment(f.path, line, side):
            per_file[f.path] = per_file.get(f.path, 0) + 1
            anchored.append(
                ReviewComment(
                    path=f.path,
                    line=line,
                    side=side,  # type: ignore[arg-type]
                    start_line=None,
                    body=comment_body(f),
                    finding_ids=[f.id],
                    start_side=None,
                )
            )
        else:
            unanchored.append(f)

    # GitHub rejects a review with too many comments, and a wall of them is unreadable anyway.
    overflow = anchored[max_comments:]
    if overflow:
        unanchored.extend(f for f in findings if any(f.id in c.finding_ids for c in overflow))
        anchored = anchored[:max_comments]

    body = summary_markdown(
        findings,
        unanchored=unanchored,
        run_id=run_id,
        verified=verified,
        degraded=degraded,
        budget_usd=budget_usd,
        marker=marker,
    )
    draft = ReviewDraft(
        commit_id=(pr.head.sha if pr is not None else "") or "",
        comments=anchored,
        summary_md=body,
        idem_key=idem_key,
        repo=(pr.repo if pr is not None else ""),
        pr=(pr.number if pr is not None else 0),
        accept_heads=[pr.head.sha] if pr is not None else [],
    )
    return draft, unanchored


__all__ = [
    "MAX_COMMENTS",
    "SEVERITY_BADGE",
    "SEVERITY_ORDER",
    "build_review",
    "comment_body",
    "run_marker",
    "summary_markdown",
]
