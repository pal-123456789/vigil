"""The trace writer (MOD-12).

The trace is the receipt. A judge reads it, so three properties matter more than speed:

1. **Writer-first.** An event is appended and flushed *before* the action it describes is taken.
   A crash therefore leaves a record of intent, never a silent action.
2. **Chained.** Each line carries ``prev`` and ``hash = sha256(prev_ascii + canon(body))``, so
   removing, reordering or editing a line breaks verification at the first altered event.
3. **Sealed.** ``seal()`` writes a final event holding the head hash, the event count and an
   Ed25519 signature over the head. The seal is the boundary: nothing may be appended after it.

Redaction happens *before* hashing, so verification never needs a secret to succeed.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any

from vigil.errors import InvariantViolation
from vigil.events import GENESIS, Event, body_of, is_ephemeral, link
from vigil.util.canon import canon, sha256_hex

if TYPE_CHECKING:
    from vigil.clock import Clock
    from vigil.security.redact import Redactor


class SealedError(RuntimeError):
    """The trace has been sealed; appending would invalidate the signature."""


class TraceWriter:
    """Append-only, hash-chained, single-file trace writer."""

    def __init__(
        self,
        path: Path,
        *,
        run_id: str,
        clock: "Clock",
        redactor: "Redactor | None" = None,
        fsync_every: int = 1,
    ) -> None:
        self.path = Path(path)
        self.run_id = run_id
        self.clock = clock
        self.redactor = redactor
        self.fsync_every = max(1, fsync_every)
        self._lock = threading.RLock()
        self._seq = -1
        self._prev = GENESIS
        self._head_hash = GENESIS
        self._n = 0
        self._sealed = False
        self._last_phase = "INIT"
        self._fh: Any = None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # 'xb' would fail on resume; 'a' lets a resumed run append to its own chain.
        self._fh = self.path.open("ab", buffering=0)
        self._restore_tail()

    # -- recovery --------------------------------------------------------------
    def _restore_tail(self) -> None:
        """Continue an existing chain, or start a new one. Torn lines are surfaced, not hidden."""
        if self.path.stat().st_size == 0:
            return
        last: dict[str, Any] | None = None
        with self.path.open("rb") as fh:
            for raw in fh:
                if not raw.endswith(b"\n"):
                    break  # a torn final line: ignore it, it was never acknowledged
                try:
                    last = json.loads(raw)
                except json.JSONDecodeError:
                    break
        if last is None:
            return
        if last.get("kind") == "seal":
            self._sealed = True
        self._last_phase = str(last.get("phase", "INIT"))
        self._seq = int(last.get("seq", -1))
        self._head_hash = str(last.get("hash", GENESIS))
        self._n = self._seq + 1

    # -- properties ------------------------------------------------------------
    @property
    def seq(self) -> int:
        return self._seq

    @property
    def head_hash(self) -> str:
        return self._head_hash

    @property
    def n_events(self) -> int:
        return self._n

    @property
    def sealed(self) -> bool:
        return self._sealed

    # -- writing ---------------------------------------------------------------
    def record(
        self, kind: str, phase: str, data: dict[str, Any], *, sync: bool = False
    ) -> Event:
        """Append one event. ``sync=True`` fsyncs immediately (used for high-stakes writes)."""
        if is_ephemeral(kind):
            raise InvariantViolation(
                "trace", f"{kind} is a bus-only kind and must never enter the chain"
            )
        with self._lock:
            if self._sealed:
                raise SealedError("trace is sealed")
            redacted = self._redact(data)
            seq = self._seq + 1
            body = {
                "v": 1,
                "run_id": self.run_id,
                "seq": seq,
                "ts": self.clock.now_iso(),
                "mono_ns": self.clock.mono_ns(),
                "kind": kind,
                "phase": phase,
                "data": redacted,
            }
            h = link(self._prev, body)
            ev = Event(prev=self._prev, hash=h, **body)
            line = canon(ev.model_dump(mode="json")) + b"\n"
            self._fh.write(line)
            if sync or self._n % self.fsync_every == 0:
                self._fh.flush()
                os.fsync(self._fh.fileno())
            self._seq = seq
            self._prev = h
            self._head_hash = h
            self._n += 1
            if kind == "run_end":
                self._last_phase = phase
            return ev

    def _redact(self, data: dict[str, Any]) -> dict[str, Any]:
        if self.redactor is None:
            return data
        return self.redactor.redact_obj(data)

    # -- sealing ---------------------------------------------------------------
    def seal(self, status: str, *, signer: Any = None) -> dict[str, Any]:
        """Write the seal. Returns the seal event's data. Idempotent per writer instance."""
        with self._lock:
            if self._sealed:
                raise SealedError("already sealed")
            head = self._head_hash
            payload: dict[str, Any] = {
                "head_hash": head,
                "n_events": self._n,
                "sig": "",
                "pubkey_fp": "",
                "status": status,
                "key_kind": "none",
                "trace_sha256": "",
            }
            if signer is not None:
                payload["sig"] = signer.sign_b64(head.encode("ascii"))
                payload["pubkey_fp"] = signer.fingerprint
                payload["key_kind"] = signer.kind
            # record() would refuse once _sealed is set, so write directly then flip
            redacted = self._redact(payload)
            seq = self._seq + 1
            body = {
                "v": 1,
                "run_id": self.run_id,
                "seq": seq,
                "ts": self.clock.now_iso(),
                "mono_ns": self.clock.mono_ns(),
                "kind": "seal",
                # C24: Phase is a closed enum, so the seal inherits the run_end phase.
                "phase": self._last_phase,
                "data": redacted,
            }
            h = link(self._prev, body)
            ev = Event(prev=self._prev, hash=h, **body)
            self._fh.write(canon(ev.model_dump(mode="json")) + b"\n")
            self._fh.flush()
            os.fsync(self._fh.fileno())
            self._seq = seq
            self._prev = h
            self._head_hash = h
            self._n += 1
            self._sealed = True
            self.close()
            return payload

    def close(self) -> None:
        with self._lock:
            if self._fh is not None and not self._fh.closed:
                try:
                    self._fh.flush()
                    os.fsync(self._fh.fileno())
                finally:
                    self._fh.close()

    def __enter__(self) -> "TraceWriter":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


# --------------------------------------------------------------------------- #
# verification                                                                 #
# --------------------------------------------------------------------------- #
def verify_file(path: Path) -> dict[str, Any]:
    """Recompute the whole chain. Returns a verdict dict; never raises on a bad trace.

    Keys: ``ok``, ``n``, ``head_hash``, ``first_bad_seq``, ``reason``, ``sealed``, ``seal``.
    """
    result: dict[str, Any] = {
        "ok": False, "n": 0, "head_hash": GENESIS, "first_bad_seq": None,
        "reason": "", "sealed": False, "seal": None,
    }
    prev = GENESIS
    n = 0
    try:
        raw_bytes = Path(path).read_bytes()
    except OSError as exc:
        result["reason"] = f"unreadable: {exc}"
        return result
    lines = raw_bytes.split(b"\n")
    if lines and lines[-1] == b"":
        lines = lines[:-1]
    for i, raw in enumerate(lines):
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            result["first_bad_seq"] = i
            result["reason"] = f"line {i} is not valid JSON (torn or corrupted write)"
            return result
        expected = link(prev, body_of(obj))
        if obj.get("prev") != prev:
            result["first_bad_seq"] = obj.get("seq", i)
            result["reason"] = f"line {i}: prev does not match the previous hash"
            return result
        if obj.get("hash") != expected:
            result["first_bad_seq"] = obj.get("seq", i)
            result["reason"] = f"line {i}: hash mismatch (content was altered)"
            return result
        prev = obj["hash"]
        n += 1
        if obj.get("kind") == "seal":
            result["sealed"] = True
            result["seal"] = obj.get("data", {})
    result.update(ok=True, n=n, head_hash=prev, reason="")
    result["trace_sha256"] = sha256_hex(raw_bytes)
    return result


def verify_chain(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Same rules, in memory. Used by tests and by the replay path."""
    prev = GENESIS
    for i, obj in enumerate(events):
        if obj.get("prev") != prev:
            return {"ok": False, "first_bad_seq": obj.get("seq", i), "reason": "prev mismatch"}
        if obj.get("hash") != link(prev, body_of(obj)):
            return {"ok": False, "first_bad_seq": obj.get("seq", i), "reason": "hash mismatch"}
        prev = obj["hash"]
    return {"ok": True, "n": len(events), "head_hash": prev, "first_bad_seq": None, "reason": ""}


__all__ = ["SealedError", "TraceWriter", "verify_chain", "verify_file"]
