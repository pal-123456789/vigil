"""Render a shadow run: what WOULD be posted, in the form a reviewer can check.

A dry run that prints a JSON blob is technically a dry run and practically useless. This renders the
review as it would appear, plus a diff of the effect set against a previous run, so a reviewer can see
both the content and whether anything changed since last time.

Determinism matters here for the same reason it does everywhere else in this project: the output is
meant to be diffed between runs, and a rendering with a timestamp in it cannot be.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def render_shadow(summary: dict[str, Any]) -> str:
    """The review as it would be posted, then the list of writes that were suppressed.

    Sections in the order a reviewer wants them: what would change, then what it would say, then the
    machine-readable detail.
    """
    records = list(summary.get("records") or [])
    lines: list[str] = []
    lines.append("# Shadow run — nothing was written")
    lines.append("")
    lines.append(
        "The review below was composed and validated exactly as in a real run. The forge was replaced "
        "with one that records instead of writing, so no comment, review or commit left this machine."
    )
    lines.append("")

    pending = next((r for r in records if r.get("action") == "create_pending_review"), None)
    submitted = next((r for r in records if r.get("action") == "submit_review"), None)

    lines.append("## What would have been written")
    lines.append("")
    if not records:
        lines.append("Nothing. Either the run found nothing to say, or it did not reach ACT.")
        lines.append("")
        return "\n".join(lines)
    lines.append("| action | target | detail |")
    lines.append("|---|---|---|")
    for record in records:
        target = str(record.get("target", ""))
        detail = str(record.get("detail", ""))
        lines.append(f"| `{record.get('action', '?')}` | {target} | {detail} |")
    lines.append("")

    if pending is not None:
        payload = dict(pending.get("payload") or {})
        comments = list(payload.get("comments") or [])
        lines.append("## The review body")
        lines.append("")
        lines.append("```markdown")
        lines.append(str(payload.get("summary_md", "")).rstrip())
        lines.append("```")
        lines.append("")
        lines.append(f"## The {len(comments)} inline comment(s)")
        lines.append("")
        for comment in comments:
            where = f"{comment.get('path', '?')}:{comment.get('line', '?')}"
            lines.append(f"### `{where}`")
            lines.append("")
            lines.append("```markdown")
            lines.append(str(comment.get("body", "")).rstrip())
            lines.append("```")
            lines.append("")

    if submitted is None and pending is not None:
        lines.append(
            "> The review was staged and **never submitted** — the run stopped between the two steps, "
            "which is the state a kill deliberately leaves behind."
        )
        lines.append("")
    return "\n".join(lines)


def shadow_diff(before: dict[str, Any], after: dict[str, Any]) -> str:
    """What changed between two shadow runs, in words.

    The question a reviewer asks before approving an agent is "what will it do differently now?", and
    that is exactly what a diff of two dry runs answers.
    """
    b = _effect_set(before)
    a = _effect_set(after)
    added = sorted(a - b)
    removed = sorted(b - a)

    if not added and not removed:
        return "No change: the same writes would be performed."

    lines = ["The effect set changed."]
    if added:
        lines.append("")
        lines.append(f"**{len(added)} write(s) would be NEW:**")
        lines.extend(f"- `{item}`" for item in added)
    if removed:
        lines.append("")
        lines.append(f"**{len(removed)} write(s) would NO LONGER happen:**")
        lines.extend(f"- `{item}`" for item in removed)
    return "\n".join(lines)


def _effect_set(summary: dict[str, Any]) -> set[str]:
    """A stable identity per effect, so two runs can be compared without comparing prose.

    The identity is the action plus the target plus the number of comments -- NOT the comment bodies.
    Comparing bodies would make every run look changed whenever a model rephrases itself, which is
    noise rather than a signal about what the agent will DO.
    """
    out: set[str] = set()
    for record in summary.get("records") or []:
        action = str(record.get("action", "?"))
        target = str(record.get("target", ""))
        detail = str(record.get("detail", ""))
        out.add(f"{action} {target} {detail}")
    return out


def write_shadow(root: Path, summary: dict[str, Any], *, name: str = "shadow") -> tuple[Path, Path]:
    """Write the rendered review and its JSON twin. Returns both paths."""
    base = Path(root) / "shadow"
    base.mkdir(parents=True, exist_ok=True)
    md = base / f"{name}.md"
    js = base / f"{name}.json"
    md.write_text(render_shadow(summary), encoding="utf-8")
    js.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return md, js


__all__ = ["render_shadow", "shadow_diff", "write_shadow"]
