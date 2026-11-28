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

from vigil.errors import InvariantViolation, SealedError
from vigil.events import GENESIS, Event, body_of, is_ephemeral, link
from vigil.util.canon import canon, sha256_hex

if TYPE_CHECKING:
    from vigil.clock import Clock
    from vigil.security.redact import Redactor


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
        # A torn final line must be CUT before anything is appended. Opening in "a" and simply
        # skipping the partial bytes would concatenate the next event onto them, producing a line
        # that is not valid JSON and a trace that can never verify. `_repaired_bytes` records what
        # was dropped so the caller can emit `trace_repaired`.
        self._repaired_bytes = self._restore_tail()
        self._fh = self.path.open("ab", buffering=0)

    # -- recovery --------------------------------------------------------------
    def _restore_tail(self) -> int:
        """Continue an existing chain, cutting a torn tail. Returns the bytes dropped.

        Two things were wrong here at first and both broke resume:

        * ``_prev`` was never restored, so the first appended event carried ``prev=GENESIS`` and
          the chain failed verification at the join. Every resumed run produced a broken trace.
        * a partial final line was skipped but left on disk, and the file was reopened for append,
          so the next event was written onto the partial bytes.

        A readable-but-unparseable line that is NOT the last one is a genuinely corrupt trace, not
        a torn write, and restoring from it would be dishonest: that raises.
        """
        # A brand-new trace has no file yet, because this now runs before the handle is opened.
        if not self.path.exists():
            return 0
        size = self.path.stat().st_size
        if size == 0:
            return 0
        good_bytes = 0
        last: dict[str, Any] | None = None
        with self.path.open("rb") as fh:
            while True:
                start = fh.tell()
                raw = fh.readline()
                if not raw:
                    break
                if not raw.endswith(b"\n"):
                    # a torn final line: cut it and continue from the last complete event
                    break
                try:
                    parsed = json.loads(raw)
                except json.JSONDecodeError as exc:
                    if fh.tell() >= size:
                        break  # torn final line that happens to end in a newline
                    raise InvariantViolation("trace", f"corrupt trace at byte {start}: {exc.msg}") from exc
                last = parsed
                good_bytes = fh.tell()
        dropped = size - good_bytes
        if dropped:
            with self.path.open("r+b") as fh:
                fh.truncate(good_bytes)
        if last is None:
            return dropped
        if last.get("kind") == "seal":
            self._sealed = True
        self._last_phase = str(last.get("phase", "INIT"))
        self._seq = int(last.get("seq", -1))
        self._head_hash = str(last.get("hash", GENESIS))
        self._n = self._seq + 1
        # THE FIX: the chain must continue from the restored head, not from GENESIS.
        self._prev = self._head_hash
        return dropped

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

    @property
    def repaired_bytes(self) -> int:
        """How many bytes of a torn tail were cut when this writer opened the file."""
        return self._repaired_bytes

    # -- writing ---------------------------------------------------------------
    def record(self, kind: str, phase: str, data: dict[str, Any], *, sync: bool = False) -> Event:
        """Append one event. ``sync=True`` fsyncs immediately (used for high-stakes writes)."""
        if is_ephemeral(kind):
            raise InvariantViolation("trace", f"{kind} is a bus-only kind and must never enter the chain")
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
        """Normalise timing, then redact secrets -- both BEFORE the hash.

        Timing must be zeroed under a fixed clock or two identical runs differ in `duration_ms`
        and the trace is no longer byte-identical. That is not a cosmetic difference: the replay
        claim is exactly "the same inputs produce the same bytes".
        """
        out = data
        if getattr(self.clock, "zero_timing", False):
            normalise = getattr(self.clock, "normalize_timing", None)
            if normalise is not None:
                out = normalise(out)
        if self.redactor is None:
            return out
        return self.redactor.redact_obj(out)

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
def verify_file(path: Path, *, pubkey: bytes | None = None) -> dict[str, Any]:
    """Recompute the whole chain. Returns a verdict dict; never raises on a bad trace.

    Keys: ``ok``, ``n``, ``head_hash``, ``first_bad_seq``, ``reason``, ``sealed``, ``seal``.
    """
    result: dict[str, Any] = {
        "ok": False,
        "n": 0,
        "head_hash": GENESIS,
        "first_bad_seq": None,
        "reason": "",
        "sealed": False,
        "seal": None,
    }
    prev = GENESIS
    n = 0
    pre_seal_head = GENESIS  # the chain head immediately BEFORE the seal line; set when a seal is seen
    seal_seq: Any = None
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
        head_before_this_line = prev
        prev = obj["hash"]
        n += 1
        if obj.get("kind") == "seal":
            pre_seal_head = head_before_this_line
            if result["sealed"]:
                # A second seal means the file was appended to after being sealed.
                result["first_bad_seq"] = obj.get("seq", i)
                result["reason"] = f"line {i}: a second seal (the trace was appended to)"
                return result
            result["sealed"] = True
            result["seal"] = obj.get("data", {})
            seal_seq = obj.get("seq", i)

    result.update(ok=True, n=n, head_hash=prev, reason="")
    result["trace_sha256"] = sha256_hex(raw_bytes)

    # ---- THE SEAL'S OWN CLAIMS, which were recorded and never checked ----
    #
    # Recording a seal without validating it made `sealed: True` mean only "a seal line exists". A trace
    # whose seal declared the wrong event count, the wrong head, or a signature made by a different key
    # verified exactly like a genuine one. Three checks, in the order the CLI reports them:
    seal = result.get("seal")
    if result["sealed"] and isinstance(seal, dict):
        # (a) the seal must be the LAST line: anything after it was appended to a sealed trace
        last_seq = json.loads(lines[-1]).get("seq") if lines else None
        if seal_seq != last_seq:
            result.update(
                ok=False,
                first_bad_seq=seal_seq,
                reason=f"event after the seal (seal at seq {seal_seq}, last event at seq {last_seq})",
            )
            return result
        # (b) the declared count must equal the events before the seal
        declared = seal.get("n_events")
        if isinstance(declared, int) and declared != n - 1:
            result.update(
                ok=False,
                first_bad_seq=seal_seq,
                reason=f"seal declares {declared} events but {n - 1} were found before it",
            )
            return result
        # (b2) the seal must name the head the chain ACTUALLY had before it. Without this a forger can
        # alter an early event, recompute every later hash (the chain is only self-consistent, it has no
        # secret), keep the original seal's head_hash/sig fields, and still pass: the signature is over
        # the OLD head, which the seal itself still declares. Binding the declaration to the recomputed
        # chain closes that. It applies to unsigned seals too (a mismatch there is a malformed seal).
        declared_head = seal.get("head_hash")
        if declared_head != pre_seal_head:
            result.update(
                ok=False,
                first_bad_seq=seal_seq,
                reason=(
                    f"seal declares head {str(declared_head)[:12]}… but the chain head before the seal "
                    f"is {pre_seal_head[:12]}… (the trace was rewritten and re-chained)"
                ),
            )
            return result
        # (c) the signature, when the trace was sealed with a key
        result["signature_checked"] = False
        if str(seal.get("key_kind", "none")) != "none" and seal.get("sig"):
            if pubkey is None:
                # NOT a failure: an unverifiable signature is not a false one. But the caller must be
                # able to tell integrity from authorship, so the result says which it established.
                result["signature_status"] = "not_checked_no_pubkey"
            else:
                try:
                    from vigil.security.seal import fingerprint_of, verify_seal

                    sealed_fp = str(seal.get("pubkey_fp", ""))
                    supplied_fp = fingerprint_of(pubkey)
                    if sealed_fp and sealed_fp != supplied_fp:
                        # Say WHY it fails: a different key signed this, not a corrupted signature.
                        result.update(
                            ok=False,
                            first_bad_seq=seal_seq,
                            reason=(
                                f"wrong_key: the seal was made by key {sealed_fp}, "
                                f"the public key supplied is {supplied_fp}"
                            ),
                        )
                        result["signature_status"] = "wrong_key"
                        result["signature_checked"] = True
                        return result
                    verdict = verify_seal(str(seal.get("head_hash", "")), str(seal.get("sig", "")), pubkey)
                    result["signature_checked"] = True
                    if not bool(getattr(verdict, "ok", False)):
                        result.update(
                            ok=False,
                            first_bad_seq=seal_seq,
                            reason="bad_signature: the seal's signature does not verify",
                        )
                        result["signature_status"] = "invalid"
                        return result
                    result["signature_status"] = "valid"
                except Exception as exc:  # noqa: BLE001 - a broken key is a verdict, not a crash
                    # The caller ASKED for a signature check; failing to perform it is a failure, never
                    # a pass. (Fail closed: ok stays True only when the signature was actually verified.)
                    result.update(
                        ok=False,
                        first_bad_seq=seal_seq,
                        reason=f"signature_error: could not check the signature ({type(exc).__name__})",
                    )
                    result["signature_status"] = f"error:{type(exc).__name__}"
                    return result
        else:
            # An unsigned seal proves integrity since sealing and NOT authorship. Say so in the result
            # rather than leaving a caller to infer it.
            result["signature_status"] = "unsigned"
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
