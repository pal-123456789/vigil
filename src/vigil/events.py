"""Trace event envelope and catalogue (MOD-00 §7 + §12).

An event is the unit of the audit trail. The envelope carries the hash-chain links, so the
ordering and serialization rules here are load-bearing: ``seq`` is gapless from 0 and ``hash``
covers ``canon(body)`` where *body* excludes ``prev``/``hash`` themselves.

Two classes of event exist:

* **chained** — written to the trace file, hashed into the chain, replayable byte-for-byte.
* **ephemeral** — published on the in-process bus only and **never** hash-chained
  (``heartbeat`` at 1 Hz, ``proc_tree`` at ~4 Hz). Chaining them would make a fixed-clock replay
  depend on wall-clock sampling, so :func:`is_ephemeral` is the guard the writer uses.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from vigil.errors import SealedError
from vigil.util.canon import canon, sha256_hex

ENVELOPE_V = 1
CHAIN_ID = "sha256-chain/1"
GENESIS = sha256_hex(b"vigil-genesis")

# --------------------------------------------------------------------------- #
# the closed vocabulary                                                       #
# --------------------------------------------------------------------------- #
#: Every kind in MOD-00 §7 plus the rows MOD-00 §12 registers (21-26 Nov).
ChainedKind = Literal[
    # §7
    "run_start",
    "config_loaded",
    "phase_enter",
    "phase_exit",
    "plan",
    "fragment",
    "quarantine",
    "canary_tripped",
    "gather",
    "llm_call",
    "analyzer_run",
    "finding",
    "finding_rejected",
    "sandbox_spawn",
    "test_run",
    "diagnosis",
    "fix_proposed",
    "fix_outcome",
    "tool_call",
    "policy_decision",
    "approval_required",
    "approval_granted",
    "review_staged",
    "review_submitted",
    "review_discarded",
    "push",
    "retry",
    "breaker",
    "chaos_injected",
    "degraded",
    "budget",
    "budget_exhausted",
    "kill_requested",
    "sandbox_kill",
    "cancelled",
    "question_posted",
    "error",
    "run_end",
    "seal",
    # §12 21 Nov / 22 Nov / 26 Nov additions
    "run_resumed",
    "trace_repaired",
    "trace_deleted",
    "ingest",
    "contained",
    "outbound_sanitized",
    "egress_check",
    "trap_case",
    "injection_screen",
    "compensation_write",
    "mc_denied",
    "phase_skipped",
    "act_order",
    "observer_error",
    "osv_cache",
    # 29 Nov: written by forge/checkrun.py (the per-phase commit status) but never declared here.
    "check_run",
]

#: Bus-only kinds. Never written to the chain (T-01-33 asserts their absence from a trace).
EPHEMERAL_KINDS: frozenset[str] = frozenset({"heartbeat", "proc_tree"})

#: Required ``data`` fields per kind, from the §7 table. ``binding`` hashes are not checked
#: here — the writer validates that separately.
REQUIRED_DATA: dict[str, frozenset[str]] = {
    "run_start": frozenset({"trigger", "mode", "limits", "versions", "pubkey"}),
    "config_loaded": frozenset({"source", "digest"}),
    "phase_enter": frozenset({"phase"}),
    "phase_exit": frozenset({"phase"}),
    "plan": frozenset({"steps"}),
    "fragment": frozenset({"fid", "provenance", "trust", "source_ref", "bytes"}),
    "quarantine": frozenset({"fid", "classifier"}),
    "canary_tripped": frozenset({"where", "canary_id"}),
    "gather": frozenset({"files"}),
    "llm_call": frozenset({"purpose", "model"}),
    "analyzer_run": frozenset({"name", "status"}),
    "finding": frozenset({"category", "path", "line"}),
    "finding_rejected": frozenset({"reason"}),
    "sandbox_spawn": frozenset({"workspace", "kind"}),
    "test_run": frozenset({"sha", "side"}),
    "diagnosis": frozenset({"root_cause"}),
    "fix_proposed": frozenset({"patch_digest"}),
    "fix_outcome": frozenset({"route"}),
    "tool_call": frozenset({"call_id", "tool", "status"}),
    "policy_decision": frozenset({"call_id", "tool", "decision", "rule_id"}),
    "approval_required": frozenset({"call_id"}),
    "approval_granted": frozenset({"call_id"}),
    "review_staged": frozenset({"review_id"}),
    "review_submitted": frozenset({"review_id"}),
    "review_discarded": frozenset({"review_id"}),
    "push": frozenset({"branch", "commit_sha"}),
    "retry": frozenset({"dependency", "attempt"}),
    "breaker": frozenset({"dependency", "state"}),
    "chaos_injected": frozenset({"fault", "point"}),
    "degraded": frozenset({"capability", "why"}),
    "budget": frozenset({"cost_usd"}),
    "budget_exhausted": frozenset({"which"}),
    "kill_requested": frozenset({"channel", "reason"}),
    "sandbox_kill": frozenset({"tier", "ok"}),
    "cancelled": frozenset({"pending_not_started", "inflight_aborted"}),
    "question_posted": frozenset({"text"}),
    "error": frozenset({"error_class"}),
    "run_end": frozenset({"status", "reasons"}),
    "seal": frozenset({"head_hash", "n_events", "sig", "pubkey_fp"}),
    "run_resumed": frozenset({"from_phase"}),
    "trace_repaired": frozenset({"dropped_bytes"}),
    "trace_deleted": frozenset({"run_id"}),
    "ingest": frozenset({"carrier", "outcome"}),
    "contained": frozenset({"cause"}),
    "outbound_sanitized": frozenset({"changed"}),
    "egress_check": frozenset({"host", "ok"}),
    "trap_case": frozenset({"case", "outcome"}),
    "injection_screen": frozenset({"fid", "decision"}),
    "compensation_write": frozenset({"route", "target", "ok"}),
    "mc_denied": frozenset({"route", "reason"}),
    "phase_skipped": frozenset({"phase", "reason"}),
    "act_order": frozenset({"variant"}),
    "observer_error": frozenset({"observer"}),
    "osv_cache": frozenset({"hit"}),
    "check_run": frozenset({"state", "context", "check_id"}),
}


def is_ephemeral(kind: str) -> bool:
    """True for bus-only kinds that must never be hash-chained."""
    return kind in EPHEMERAL_KINDS


def is_chained(kind: str) -> bool:
    """True for kinds the trace writer will accept."""
    return not is_ephemeral(kind)


# --------------------------------------------------------------------------- #
# the envelope                                                                #
# --------------------------------------------------------------------------- #
class Event(BaseModel):
    """One trace line. Frozen: an event is never mutated after it is written."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    v: int = ENVELOPE_V
    run_id: str
    seq: int = Field(ge=0)
    ts: str
    mono_ns: int = Field(ge=0)
    kind: str
    phase: str
    data: dict[str, Any] = Field(default_factory=dict)
    prev: str
    hash: str = ""

    # -- chain -----------------------------------------------------------------
    def body(self) -> dict[str, Any]:
        """The hashed portion: everything except the two chain-link fields."""
        return {
            "v": self.v,
            "run_id": self.run_id,
            "seq": self.seq,
            "ts": self.ts,
            "mono_ns": self.mono_ns,
            "kind": self.kind,
            "phase": self.phase,
            "data": self.data,
        }

    def computed_hash(self) -> str:
        """``sha256_hex(prev_ascii + canon(body))`` — the §1 chain rule."""
        return link(self.prev, self.body())

    def verify_hash(self) -> bool:
        return self.hash == self.computed_hash()

    def line(self) -> bytes:
        """The exact bytes written to the trace file (canonical + ``\\n``)."""
        return canon(self.model_dump(mode="json")) + b"\n"


def body_of(event: dict[str, Any]) -> dict[str, Any]:
    """Same as :meth:`Event.body` but for a raw parsed line (verifier path)."""
    return {k: event[k] for k in ("v", "run_id", "seq", "ts", "mono_ns", "kind", "phase", "data")}


def link(prev: str, body: dict[str, Any]) -> str:
    """``sha256_hex(prev.encode("ascii") + canon(body))``. No separator, per the contract."""
    if not isinstance(prev, str):
        raise TypeError("prev must be a hex string")
    return sha256_hex(prev.encode("ascii") + canon(body))


def make_event(
    *,
    run_id: str,
    seq: int,
    ts: str,
    mono_ns: int,
    kind: str,
    phase: str,
    data: dict[str, Any],
    prev: str,
) -> Event:
    """Build a fully linked event. Refuses ephemeral kinds (they are never chained)."""
    if is_ephemeral(kind):
        raise ValueError(f"{kind} is bus-only and must not be chained")
    body = {
        "v": ENVELOPE_V,
        "run_id": run_id,
        "seq": seq,
        "ts": ts,
        "mono_ns": mono_ns,
        "kind": kind,
        "phase": phase,
        "data": data,
    }
    return Event(prev=prev, hash=link(prev, body), **body)


def check_data(kind: str, data: dict[str, Any]) -> list[str]:
    """Return the required-but-missing keys for *kind* (empty list when satisfied).

    Returns a list rather than raising so a caller can decide between failing a run and
    recording a degraded event.
    """
    required = REQUIRED_DATA.get(kind)
    if required is None:
        return []
    return sorted(required - set(data))


__all__ = [
    "CHAIN_ID",
    "ENVELOPE_V",
    "EPHEMERAL_KINDS",
    "GENESIS",
    "REQUIRED_DATA",
    "ChainedKind",
    "Event",
    "SealedError",
    "body_of",
    "check_data",
    "is_chained",
    "is_ephemeral",
    "link",
    "make_event",
]
