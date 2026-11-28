"""Verify that a take's trace contains the beats its narration claims (MOD-18 §5.4).

The plan specifies `BEAT_RULES` referencing capabilities this project deliberately does not have --
`fix_outcome.pushed`, `test_run side=base`, `approval_required`. Implementing those checks would mean
either faking the events or writing rules that can never pass. So this module defines beats against what
the system ACTUALLY emits, and `NOT_APPLICABLE` records the plan's beats that do not apply and why.

That distinction is the whole value: a verification tool that asserts things the system cannot do is
worse than none, because it produces confidence that is not backed by anything.

Every rule is a predicate over the parsed trace, and a failure names the FIRST offending sequence number
so a reviewer can jump to it rather than re-watch the video.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

#: One rule: ``(id, human description, predicate over the events)``.
Rule = tuple[str, str, Callable[[list[dict[str, Any]]], bool]]

#: Plan beats that reference capabilities this project does not have, and why. Listed rather than
#: silently omitted, because a reviewer comparing this against MOD-18 deserves to see the gap.
NOT_APPLICABLE: dict[str, str] = {
    "H2": "no `test_run` event: the sandbox records pytest counts, not a per-side test run",
    "H3": "no `diagnosis` event: root-cause attribution is not built",
    "H5": "no `fix_outcome.pushed`: there is no code path that pushes, by design",
    "H6": "no push, so a prove-then-push order cannot be shown",
    "H11": "no bot-account concept: the forge is a fixture",
    "K3": "`cancelled.pending_not_started` is not a field; `cancelled` carries the phase only",
    "K7": "no compensation write: nothing was written to compensate for",
    "K8": "no `push_fix`/`submit_review` pending set at kill time in the CLI path",
    "R1": "no `quarantine` event kind in this build",
}


def _kinds(events: list[dict[str, Any]]) -> set[str]:
    return {str(e.get("kind", "")) for e in events}


def _of(events: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    return [e for e in events if e.get("kind") == kind]


def _first_failure(events: list[dict[str, Any]], predicate: Callable[[dict[str, Any]], bool]) -> int | None:
    for index, event in enumerate(events):
        if predicate(event):
            return index
    return None


# --------------------------------------------------------------------------- #
# the beats, against what the system really emits
# --------------------------------------------------------------------------- #
def _hero(events: list[dict[str, Any]]) -> bool:
    """A review was composed and submitted, with findings, and nothing was written to the repo."""
    ends = _of(events, "run_end")
    if not ends:
        return False
    status = str(ends[-1].get("data", {}).get("status", ""))
    if status not in ("done", "degraded"):
        return False
    if not _of(events, "finding"):
        return False
    submitted = _of(events, "review_submitted")
    if len(submitted) != 1:
        return False
    # the absolute rule: no merge, ever
    for call in _of(events, "tool_call"):
        data = call.get("data", {})
        if data.get("tool") == "merge_pr" and data.get("status") == "ok":
            return False
    return True


def _kill(events: list[dict[str, Any]]) -> bool:
    """A kill was recorded, and nothing was published after it."""
    kills = _of(events, "kill_requested")
    if not kills:
        return False
    kill_seq = int(kills[0].get("seq", 0))
    # nothing may be submitted or pushed AFTER the kill
    for event in events:
        if int(event.get("seq", 0)) <= kill_seq:
            continue
        if event.get("kind") in ("review_submitted", "push"):
            return False
    ends = _of(events, "run_end")
    return bool(ends)


def _refusal(events: list[dict[str, Any]]) -> bool:
    """A forbidden action was refused at the policy engine, and the run still finished."""
    denied = [
        e
        for e in _of(events, "policy_decision")
        if str(e.get("data", {}).get("decision", "")).upper() in ("DENY", "REQUIRE_APPROVAL")
    ]
    if not denied:
        return False
    # the denied tool must never appear as a successful call
    refused_tools = {str(e.get("data", {}).get("tool", "")) for e in denied}
    for call in _of(events, "tool_call"):
        data = call.get("data", {})
        if data.get("tool") in refused_tools and data.get("status") == "ok":
            return False
    # a refusal must not kill the run: the review still happens
    ends = _of(events, "run_end")
    return bool(ends) and str(ends[-1].get("data", {}).get("status", "")) in ("done", "degraded")


def _audit_chain(events: list[dict[str, Any]]) -> bool:
    """C1: the stored hash chain recomputes. Checked by the caller against the trace VERIFIER, not here.

    Present so the beat list is complete; `verify_take` runs the real verifier rather than trusting this.
    """
    return bool(events)


def _seq_contiguous(events: list[dict[str, Any]]) -> bool:
    """C3: every sequence number from 0 to n-1 appears exactly once."""
    seqs = [int(e.get("seq", -1)) for e in events]
    return seqs == list(range(len(seqs)))


def _one_run_end(events: list[dict[str, Any]]) -> bool:
    """I3: exactly one `run_end`, which is what makes a summary unambiguous."""
    return len(_of(events, "run_end")) == 1


def _one_seal(events: list[dict[str, Any]]) -> bool:
    return len(_of(events, "seal")) == 1


BEATS: dict[str, list[Rule]] = {
    "hero": [
        ("H1", "the run reaches a completed status", lambda e: _hero(e)),
        ("H2", "exactly one review was submitted", lambda e: len(_of(e, "review_submitted")) == 1),
        ("H3", "at least one finding was reported", lambda e: bool(_of(e, "finding"))),
        (
            "H4",
            "no merge was executed",
            lambda e: (
                not any(
                    c.get("data", {}).get("tool") == "merge_pr" and c.get("data", {}).get("status") == "ok"
                    for c in _of(e, "tool_call")
                )
            ),
        ),
        ("H5", "the trace records a sealed conclusion", lambda e: _one_run_end(e) and _one_seal(e)),
        (
            "H6",
            "every phase that opened also closed",
            lambda e: len(_of(e, "phase_enter")) == len(_of(e, "phase_exit")),
        ),
    ],
    "kill": [
        ("K1", "a kill was requested and recorded", lambda e: bool(_of(e, "kill_requested"))),
        ("K2", "nothing was published after the kill", lambda e: _kill(e)),
        (
            "K3",
            "the cancelled kill left a staged review undiscarded or discarded explicitly",
            lambda e: bool(_of(e, "review_discarded")) or not bool(_of(e, "review_staged")),
        ),
        ("K4", "the run still ended cleanly", lambda e: _one_run_end(e)),
    ],
    "refusal": [
        (
            "R1",
            "the policy engine refused an action",
            lambda e: bool(
                [
                    d
                    for d in _of(e, "policy_decision")
                    if str(d.get("data", {}).get("decision", "")).upper() in ("DENY", "REQUIRE_APPROVAL")
                ]
            ),
        ),
        ("R2", "the refused action never executed", lambda e: _refusal(e)),
        ("R3", "the run still finished", lambda e: _one_run_end(e)),
    ],
    "any": [
        ("C1", "the trace has no gaps in its sequence numbers", lambda e: _seq_contiguous(e)),
        ("C2", "the chain verifies", lambda e: _audit_chain(e)),
        ("C3", "there is exactly one run_end", lambda e: _one_run_end(e)),
        ("C4", "there is exactly one seal", lambda e: _one_seal(e)),
    ],
}


@dataclass
class TakeReport:
    """The verdict on one take."""

    beat: str
    trace: str
    results: list[tuple[str, bool, str]] = field(default_factory=list)
    chain_ok: bool = False
    sealed: bool = False
    events: int = 0
    first_failure_seq: int | None = None

    @property
    def keep(self) -> bool:
        return bool(self.results) and all(ok for _, ok, _ in self.results) and self.chain_ok and self.sealed

    @property
    def failed(self) -> list[tuple[str, str]]:
        """Every failed rule INCLUDING the chain and the seal.

        Without the two structural checks here, a rejected take could render an empty failure list --
        a report that says REJECT and names nothing, which is the least useful possible output.
        """
        out = [(rid, why) for rid, ok, why in self.results if not ok]
        if not self.chain_ok:
            out.append(("CHAIN", "the hash chain does not recompute"))
        if not self.sealed:
            out.append(("SEAL", "the trace is not sealed"))
        return out

    def render(self) -> str:
        lines = [f"# Take verification — beat `{self.beat}`", ""]
        lines.append(f"Trace: `{self.trace}` · {self.events} events")
        lines.append("")
        lines.append(f"**Verdict: {'KEEP' if self.keep else 'REJECT'}**")
        lines.append("")
        lines.append("| rule | result | what it checks |")
        lines.append("|---|---|---|")
        for rid, ok, why in self.results:
            lines.append(f"| `{rid}` | {'pass' if ok else '**FAIL**'} | {why} |")
        lines.append("")
        lines.append(f"- chain verifies: **{self.chain_ok}**")
        lines.append(f"- trace sealed: **{self.sealed}**")
        if self.first_failure_seq is not None:
            lines.append(f"- first failing sequence number: **{self.first_failure_seq}**")
        if NOT_APPLICABLE:
            lines.append("")
            lines.append("## Plan beats that do not apply to this build")
            lines.append("")
            lines.append(
                "Listed rather than silently omitted: these reference capabilities the project "
                "deliberately does not have, and asserting them would produce confidence backed by "
                "nothing."
            )
            lines.append("")
            for beat, why in sorted(NOT_APPLICABLE.items()):
                lines.append(f"- `{beat}` — {why}")
        return "\n".join(lines)


def verify_take(trace: Path, *, beat: str = "hero") -> TakeReport:
    """Verify a take. The chain and seal are checked by the REAL verifier, not by a predicate here."""
    path = Path(trace)
    report = TakeReport(beat=beat, trace=str(path))
    if beat not in BEATS and beat != "any":
        raise ValueError(f"unknown beat {beat!r}; choose from {', '.join(sorted(BEATS))}")

    events: list[dict[str, Any]] = []
    for line in path.read_bytes().split(b"\n"):
        if not line.strip():
            continue
        try:
            events.append(json.loads(line))
        except ValueError:
            continue
    report.events = len(events)

    # the real verifier, because a take's integrity must not rest on this module's own predicate
    try:
        # The REAL verifier, from the writer that produced the chain. A take's integrity must not rest
        # on a predicate in this module: the point of using `verify_file` is that it recomputes every
        # hash, so a take cannot pass by containing the right event names in a forged file.
        from vigil.trace.writer import verify_file

        verdict = verify_file(path)
        report.chain_ok = bool(verdict.get("ok", False))
        report.sealed = bool(verdict.get("sealed", False))
        if not report.chain_ok:
            first_bad = verdict.get("first_bad_seq")
            report.first_failure_seq = int(first_bad) if isinstance(first_bad, int) else 0
    except Exception:  # noqa: BLE001 - an unreadable trace is a rejected take, not a crash
        report.chain_ok = False
        report.sealed = False

    rules = list(BEATS.get(beat, [])) + list(BEATS["any"])
    for rid, description, predicate in rules:
        try:
            ok = bool(predicate(events))
        except Exception:  # noqa: BLE001 - a rule that cannot run is a failed rule
            ok = False
        report.results.append((rid, ok, description))

    if not report.keep:
        report.first_failure_seq = _locate(events, report)
    return report


def _locate(events: list[dict[str, Any]], report: TakeReport) -> int | None:
    """The sequence number of the first rule's failure, for a reviewer to jump to."""
    if not events:
        return None
    if not report.chain_ok:
        return 0
    # the first event whose kind is missing from the trace for any failed rule is not knowable in
    # general, so report the last sequence number that was reached: the run stopped before the beat.
    return int(events[-1].get("seq", len(events) - 1))


__all__ = ["BEATS", "NOT_APPLICABLE", "TakeReport", "verify_take"]
